"""Сборка видео: задания Recorder, home.db, папки, плейлисты, FFmpeg, закрытие записей (functions/build-videos.md)."""
import base64
import json
import os
import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from cam_recorder_home.build import Builder
from cam_recorder_home.db import HomeDb
from helpers_home import UUID, Home, wait

TASKS = 'GET /v1/build/tasks'
UUID2 = 'aaaaaaaa-1d2e-4a68-9842-f46965558969'


def local(utc: str) -> datetime:
    return datetime.fromisoformat(utc.replace('Z', '+00:00')).astimezone()


def at(second: int, minute=30) -> str:
    return f'2026-11-19T18:{minute:02d}:{second:02d}.000Z'


def seg(seq, track='av', ext='ts', *, duration=2.0, created=None, after_pause=False):
    return {'track': track, 'seq': seq, 'ext': ext, 'duration': duration, 'created_at': created or at(seq % 60),
            'after_pause': after_pause}


def task(tid, *segments, rid=57, kind='build', name='test_twitch', site='Twitch', init=None, uuid=UUID):
    return {'id': tid, 'record_id': rid, 'type': kind, 'streamer_name': name, 'site': site,
            'streamer_temp_path_id': uuid, 'init': init or {}, 'segments': list(segments)}


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


class Ffmpeg:
    """Вместо FFmpeg: запоминает команды и плейлисты, создаёт файл."""

    def __init__(self):
        self.commands: list[list[str]] = []
        self.playlists: list[dict[str, str]] = []
        self.inits: list[dict[str, bytes]] = []
        self.fail = lambda cmd: False
        self.before = None

    def __call__(self, cmd, **kw):
        self.commands.append(cmd)
        inputs = [Path(cmd[i + 1]) for i, a in enumerate(cmd) if a == '-i']
        self.playlists.append({p.parent.name: p.read_text(encoding='utf-8') for p in inputs})
        self.inits.append({p.parent.name: (p.parent / 'init.mp4').read_bytes() for p in inputs
                           if (p.parent / 'init.mp4').exists()})
        if self.before:
            self.before(cmd)
        failed = self.fail(cmd)
        if isinstance(failed, Exception):
            raise failed
        if failed:
            Path(cmd[-1]).write_bytes(b'bad')
            return SimpleNamespace(returncode=1, stderr='ошибка ffmpeg')
        Path(cmd[-1]).write_bytes(b'mp4')
        return SimpleNamespace(returncode=0, stderr='')

    @property
    def outputs(self):
        return [Path(c[-1]).name for c in self.commands]


class Stand(Home):
    def __init__(self, tmp_path, **kw):
        super().__init__(tmp_path, **kw)
        self.db = HomeDb(self.cfg.home_db)
        self.ffmpeg = Ffmpeg()
        self.builder = Builder(self.cfg, self.db, self.server, self.problems, run=self.ffmpeg)
        self.give()

    def give(self, *tasks):
        self.fake.set(TASKS, (200, {'tasks': list(tasks)}))

    def work(self, rid=57, uuid=UUID) -> Path:
        return self.cfg.download_dir / '.temp' / uuid / str(rid)

    def files(self, *segments, rid=57, uuid=UUID, data=b'seg'):
        for s in segments:
            p = self.work(rid, uuid) / s['track'] / f'{s["seq"]}.{s["ext"]}'
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)

    def load(self, *tasks, files=True):
        """Задания, которые Home уже забрал, и файлы их сегментов."""
        for t in tasks:
            if files:
                self.files(*t['segments'], rid=t['record_id'], uuid=t['streamer_temp_path_id'])
        self.give(*tasks)
        self.builder.fetch()
        self.give()

    def run(self):
        self.builder.run_pass()

    def rows(self):
        return self.db.all('SELECT * FROM build_task ORDER BY id')

    def row(self, n=0):
        return self.rows()[n]

    @property
    def last_task_id(self):
        return self.db.one('SELECT last_task_id FROM setting')['last_task_id']

    def videos(self) -> list[str]:
        return sorted(str(p.relative_to(self.cfg.download_dir)).replace('\\', '/') for p in self.cfg.download_dir.glob('*/*.mp4'))

    def again(self) -> 'Builder':
        """Перезапуск программы: новая сборка на той же базе."""
        self.problems.clear_all()
        self.builder = Builder(self.cfg, self.db, self.server, self.problems, run=self.ffmpeg)
        self.builder.reset_attempts()
        return self.builder


@pytest.fixture
def home(tmp_path):
    h = Stand(tmp_path)
    yield h
    h.db.close()


# ================================================================== home.db

def test_schema(home):
    columns = {t: [c['name'] for c in home.db.all(f'PRAGMA table_info({t})')] for t in ('build_task', 'setting')}
    assert columns == {
        'build_task': ['id', 'record_id', 'type', 'streamer_name', 'site', 'streamer_temp_path_id', 'work_dir', 'init',
                       'segments', 'output', 'build', 'failed_attempts', 'error'],
        'setting': ['id', 'last_task_id']}
    assert home.db.all('SELECT * FROM setting') == [{'id': 1, 'last_task_id': 0}]
    assert home.cfg.home_db == home.cfg.dir / 'home.db'


def test_base_survives_restart(home):
    home.load(task(15, seg(1)))
    home.db.close()
    home.db = HomeDb(home.cfg.home_db)
    assert len(home.rows()) == 1 and home.last_task_id == 15


def test_local_ids_are_not_reused(home):
    home.load(task(1, seg(1)))
    first = home.row()['id']
    home.db.run('DELETE FROM build_task')
    home.load(task(2, seg(1)))
    assert home.row()['id'] == first + 1


# ================================================================== пункты 1 и 2: забрать задания

def test_fetch_request(tmp_path):
    home = Stand(tmp_path, build_tasks_limit=7)
    home.db.run('UPDATE setting SET last_task_id = 14')
    home.run()
    request = home.fake.calls[0][2]
    assert home.fake.names() == [TASKS] and dict(request.url.params) == {'after': '14', 'limit': '7'}
    home.db.close()


def test_tasks_are_saved(home):
    s = seg(1, 'video', 'm4s')
    home.give(task(15, s, init={'video': 'AAAA'}), task(16, kind='clean', rid=58, uuid=UUID2))
    home.builder.fetch()
    a, b = home.rows()
    assert (a['record_id'], a['type'], a['streamer_name'], a['site'], a['streamer_temp_path_id']) == (
        57, 'build', 'test_twitch', 'Twitch', UUID)
    assert json.loads(a['init']) == {'video': 'AAAA'} and json.loads(a['segments']) == [s]
    assert a['work_dir'] == str(home.work()) and (a['output'], a['build'], a['failed_attempts'], a['error']) == (None, 0, 0, None)
    assert Path(a['work_dir']).is_absolute() and b['work_dir'] == str(home.work(58, UUID2))
    assert home.last_task_id == 16


def test_last_task_id_is_the_largest(home):
    home.give(task(20, seg(1)), task(18, seg(2)))
    home.builder.fetch()
    assert home.last_task_id == 20


def test_no_new_tasks(home):
    home.db.run('UPDATE setting SET last_task_id = 5')
    home.builder.fetch()
    assert home.rows() == [] and home.last_task_id == 5


def test_lost_answer_is_asked_again(home):
    """Ответ с заданиями потерялся. setting.last_task_id прежний, следующий запрос возвращает те же задания."""
    home.files(seg(1))
    home.fake.set(TASKS, [httpx.ReadTimeout('потерялся'), (200, {'tasks': [task(15, seg(1))]}), (200, {'tasks': []})])
    home.run()
    assert home.rows() == [] and home.last_task_id == 0 and home.server.down.is_set()
    home.server.down.clear()
    home.run()
    assert [c[2].url.params['after'] for c in home.fake.calls] == ['0', '0'] and len(home.videos()) == 1


@pytest.mark.parametrize('bad', [{'segments': None}, {'streamer_temp_path_id': '..'}, {'streamer_temp_path_id': ''},
                                 {'record_id': '../../x'}, {'type': 'other'}])
def test_failed_transaction_changes_nothing(home, caplog, bad):
    """Транзакция не удалась: ни одного задания и прежний номер, причина в логе, сборка идёт дальше."""
    home.load(task(1, seg(1), rid=90))
    home.give(task(15, seg(1)), {**task(16, seg(2)), **bad})
    home.run()
    assert home.last_task_id == 1 and len(home.videos()) == 1 and caplog.text


def test_tasks_reset(home):
    """409 TASKS_RESET: номер 0, следующий запуск получает задания с первого. Незаконченные прежней базы выполняются."""
    home.load(task(500, seg(1)))
    home.files(seg(1), rid=58)
    home.fake.set(TASKS, [(409, {'code': 'TASKS_RESET'}), (200, {'tasks': [task(1, seg(1), rid=58)]}), (200, {'tasks': []})])
    home.run()
    assert home.last_task_id == 0 and len(home.videos()) == 1
    home.run()
    assert home.last_task_id == 1 and len(home.videos()) == 2


@pytest.mark.parametrize('reply', [(422, {'detail': 'x'}), (409, {'code': 'OTHER'}), (500, ''), (503, ''), (404, {})])
def test_other_errors_are_logged_and_build_goes_on(home, caplog, reply):
    home.load(task(3, seg(1)))
    home.fake.set(TASKS, reply)
    home.run()
    assert home.last_task_id == 3 and len(home.videos()) == 1 and caplog.text and not home.server.down.is_set()


def test_server_down_builds_saved_tasks(home):
    """Сервер недоступен. Сохранённые задания собираются, новые не запрашиваются."""
    home.load(task(3, seg(1)))
    home.fake.calls.clear()
    home.server.mark_down()
    home.run()
    assert home.fake.calls == [] and len(home.videos()) == 1


def test_no_folder_chosen(tmp_path):
    home = Stand(tmp_path, download_dir=None)
    home.run()
    assert home.fake.calls == []
    home.db.close()


def test_second_run_is_not_started(home):
    home.load(task(3, seg(1)), task(4, seg(2)))
    inner = []
    home.ffmpeg.before = lambda cmd: inner.append(home.builder.run_pass())
    assert home.builder.run_pass() is True and inner == [False, False] and len(home.videos()) == 2


def test_loop_runs_by_interval_and_resets_attempts(tmp_path):
    home = Stand(tmp_path, build_interval=0.03)
    home.load(task(3, seg(1)))
    home.db.run('UPDATE build_task SET failed_attempts = 3')
    runs = []
    real = home.builder.run_pass

    def run_pass():
        runs.append(1)
        if len(runs) == 1:
            raise RuntimeError('сбой')
        return real()
    home.builder.run_pass = run_pass
    home.builder.start()
    assert wait(lambda: len(runs) >= 3 and home.videos())
    home.builder.stop()
    home.builder.join(3)
    home.db.close()


# ================================================================== пункт 3: порядок и попытки

def test_all_tasks_in_one_run_in_order(home):
    """Пришло 5 заданий. Один запуск собирает их по очереди, не дожидаясь следующего интервала."""
    home.load(*[task(n, seg(n, created=at(n))) for n in range(1, 6)])
    home.run()
    assert len(home.ffmpeg.commands) == 5 and [r['build'] for r in home.rows()] == [1] * 5
    begins = [o.split(' - ')[0] for o in home.ffmpeg.outputs]
    assert begins == sorted(begins)


def test_one_at_a_time(home):
    home.load(*[task(n, seg(n)) for n in range(1, 4)])
    active, peak = [], []
    home.ffmpeg.before = lambda cmd: (active.append(1), peak.append(len(active)), active.pop())
    home.run()
    assert peak == [1, 1, 1]


def test_finished_tasks_are_not_taken(home):
    home.load(task(1, seg(1)))
    home.run()
    home.run()
    assert len(home.ffmpeg.commands) == 1


def test_failing_task_does_not_stop_others(home):
    """FFmpeg падает на задании записи 57. Остальные собираются в этом же запуске. После третьей неудачи — строка."""
    home.load(task(1, seg(1), rid=57), task(2, seg(1), rid=58), task(3, seg(2), rid=59))
    home.ffmpeg.fail = lambda cmd: f'{os.sep}57{os.sep}' in ' '.join(cmd)
    home.run()
    assert [r['build'] for r in home.rows()] == [0, 1, 1] and home.row()['failed_attempts'] == 1
    assert home.row()['error'] and home.problems.list() == []
    home.run()
    home.run()
    name = Path(home.row()['output']).stem
    assert home.row()['failed_attempts'] == 3 and home.problems.list() == [f'Сборка не удалась: {name}']
    assert (home.work() / 'av' / '1.ts').exists() and list(home.cfg.download_dir.rglob('*.part.mp4')) == []
    calls = len(home.ffmpeg.commands)
    home.run()
    assert len(home.ffmpeg.commands) == calls                # до перезапуска не берётся


def test_failed_task_is_tried_once_per_run(home):
    home.load(task(1, seg(1)))
    home.ffmpeg.fail = lambda cmd: True
    home.run()
    assert len(home.ffmpeg.commands) == 1


def test_restart_gives_attempts_again(home):
    home.load(task(1, seg(1)))
    home.ffmpeg.fail = lambda cmd: True
    for _ in range(4):
        home.run()
    home.ffmpeg.fail = lambda cmd: False
    home.again()
    assert home.row()['failed_attempts'] == 0
    home.run()
    assert home.row()['build'] == 1 and len(home.videos()) == 1


def test_reset_touches_only_unfinished(home):
    home.load(task(1, seg(1)), task(2, seg(2)))
    home.db.run('UPDATE build_task SET failed_attempts = 2, build = (id = 1)')
    home.again()
    assert [r['failed_attempts'] for r in home.rows()] == [2, 0]


def test_attempts_setting(tmp_path):
    home = Stand(tmp_path, build_attempts=1)
    home.load(task(1, seg(1)))
    home.ffmpeg.fail = lambda cmd: True
    home.run()
    home.run()
    assert len(home.ffmpeg.commands) == 1 and len(home.problems.list()) == 1
    home.db.close()


def test_success_clears_row_of_this_task_only(home):
    home.load(task(1, seg(1), rid=57), task(2, seg(2), rid=58))
    home.ffmpeg.fail = lambda cmd: True
    for _ in range(3):
        home.run()
    assert len(home.problems.list()) == 2
    home.db.run('UPDATE build_task SET failed_attempts = 0 WHERE record_id = 57')
    home.ffmpeg.fail = lambda cmd: False
    home.run()
    assert len(home.problems.list()) == 1 and '30.02' in home.problems.list()[0]


@pytest.mark.parametrize('error', [OSError('нет ffmpeg'), subprocess.TimeoutExpired('ffmpeg', 1)])
def test_ffmpeg_that_does_not_start(home, error):
    home.load(task(1, seg(1)))
    home.ffmpeg.fail = lambda cmd: error
    home.run()
    assert home.row()['failed_attempts'] == 1 and home.videos() == []


def test_ffmpeg_without_file_is_an_error(home):
    home.load(task(1, seg(1)))
    home.builder.ffmpeg_run = lambda cmd, **kw: SimpleNamespace(returncode=0, stderr='')
    home.run()
    assert home.row()['failed_attempts'] == 1


def test_unexpected_error_is_counted_and_others_go_on(home, monkeypatch):
    home.load(task(1, seg(1), rid=57), task(2, seg(2), rid=58))
    real = home.builder._choose_output

    def choose(row, *a):
        if row['record_id'] == 57:
            raise RuntimeError('сбой')
        return real(row, *a)
    monkeypatch.setattr(home.builder, '_choose_output', choose)
    home.run()
    assert [(r['build'], r['failed_attempts']) for r in home.rows()] == [(0, 1), (1, 0)]


# ================================================================== пункт 4: нужно ли собирать

def test_missing_file_is_skipped_and_logged(home, caplog):
    """Одного файла сегмента нет на ПК. MP4 собирается без него, номер записан в лог."""
    home.load(task(1, seg(1), seg(2), seg(3)))
    (home.work() / 'av' / '2.ts').unlink()
    home.run()
    text = home.ffmpeg.playlists[0]['av']
    assert '1.ts' in text and '3.ts' in text and '2.ts' not in text and '2.ts' in caplog.text and len(home.videos()) == 1


def test_folder_unavailable(home):
    """Диск с видео отключён. Задания не закрываются, видна ошибка с путём, попытка не считается. Подключили —
    собираются следующим запуском без перезапуска программы."""
    home.load(task(1, seg(1), kind='last'))
    away = home.cfg.download_dir.with_name('отключён')
    home.cfg.download_dir.rename(away)
    for _ in range(4):
        home.run()
    assert home.row()['build'] == 0 and home.row()['failed_attempts'] == 0 and home.row()['output'] is None
    assert len(home.problems.list()) == 1 and str(home.cfg.download_dir) in home.problems.list()[0]
    away.rename(home.cfg.download_dir)
    home.run()
    assert home.rows() == [] and len(home.videos()) == 1 and home.problems.list() == []


def test_folder_of_the_task_is_checked_not_current(home, tmp_path):
    """Папка — та, внутри которой лежит build_task.work_dir, а не текущая DOWNLOAD_DIR."""
    home.load(task(1, seg(1)))
    home.cfg.download_dir.rename(tmp_path / 'старая')
    old = home.cfg.download_dir
    home.cfg.download_dir = tmp_path / 'новая'
    home.cfg.download_dir.mkdir()
    home.run()
    assert home.row()['build'] == 0 and str(old) in home.problems.list()[0]


def test_no_main_track_files_closes_task(home):
    """Рабочую папку записи удалили вручную, папка скачивания на месте. Задание закрывается без MP4."""
    home.load(task(1, seg(1), seg(2)), files=False)
    home.run()
    assert home.row()['build'] == 1 and home.ffmpeg.commands == [] and home.videos() == []


def test_audio_only_task_closes(home):
    """В задании только звук. MP4 не создаётся, задание закрывается, файлы удаляются."""
    home.load(task(1, seg(6, 'audio', 'm4s'), seg(7, 'audio', 'm4s')))
    home.run()
    assert home.row()['build'] == 1 and home.ffmpeg.commands == []
    assert list((home.work() / 'audio').glob('*.m4s')) == []


def test_saved_mp4_is_not_built_twice(home):
    """Программу выключили после переименования MP4, но до удаления сегментов: исходники удаляются без сборки."""
    home.load(task(1, seg(1)))
    out = home.cfg.download_dir / 'test_twitch' / 'видео.mp4'
    out.parent.mkdir()
    out.write_bytes(b'mp4')
    home.db.run('UPDATE build_task SET output = ?', str(out))
    home.run()
    assert home.ffmpeg.commands == [] and home.row()['build'] == 1 and not (home.work() / 'av' / '1.ts').exists()


def test_chosen_output_is_reused(home):
    home.load(task(1, seg(1)))
    out = home.cfg.download_dir / 'test_twitch' / 'выбрано раньше.mp4'
    home.db.run('UPDATE build_task SET output = ?', str(out))
    home.run()
    assert out.read_bytes() == b'mp4'


# ================================================================== пункт 5: путь к MP4

def test_name_of_video(home):
    home.load(task(1, *[seg(n, created=at(n)) for n in (12, 13, 40)]))
    home.run()
    a, b = local(at(12)), local(at(40))
    assert home.videos() == [f'test_twitch/{a:%d.%m.%y %H.%M.%S} - {b:%H.%M.%S} twitch.mp4']
    assert home.row()['output'] == str(home.cfg.download_dir / home.videos()[0])


def test_earliest_and_latest_time_are_used(home):
    """№1 куска качался с сайта дольше №2–5 и сохранён позже них. Начало — время самого раннего."""
    home.load(task(1, seg(1, created=at(50)), seg(2, created=at(10)), seg(3, created=at(20))))
    home.run()
    assert f'{local(at(10)):%H.%M.%S} - {local(at(50)):%H.%M.%S}' in home.videos()[0]


def test_only_main_track_gives_the_time(home):
    home.load(task(1, seg(1, 'video', created=at(10)), seg(1, 'audio', created=at(1)), seg(9, 'audio', created=at(59))))
    home.run()
    assert f'{local(at(10)):%H.%M.%S} - {local(at(10)):%H.%M.%S}' in home.videos()[0]


def test_date_is_by_the_beginning(home):
    home.load(task(1, seg(1, created='2026-11-19T10:00:00.000Z'), seg(2, created='2026-11-21T09:00:00.000Z')))
    home.run()
    assert f'{local("2026-11-19T10:00:00.000Z"):%d.%m.%y}' in home.videos()[0]


def test_empty_site_is_skipped(home):
    home.load(task(1, seg(1), site=''))
    home.run()
    assert home.videos()[0].endswith(f'{local(at(1)):%H.%M.%S}.mp4')


def test_busy_name_gets_number(home):
    """Имя занято файлом или build_task.output другой строки — (2), (3)."""
    home.load(task(1, seg(1), rid=57), task(2, seg(1), rid=58), task(3, seg(1), rid=59))
    name = f'{local(at(1)):%d.%m.%y %H.%M.%S} - {local(at(1)):%H.%M.%S} twitch'
    folder = home.cfg.download_dir / 'test_twitch'
    home.db.run('UPDATE build_task SET output = ?, build = 1 WHERE record_id = 58', str(folder / f'{name}.mp4'))
    folder.mkdir()
    (folder / f'{name} (2).mp4').write_bytes(b'old')
    home.run()
    assert [Path(home.row(0)['output']).name, Path(home.row(2)['output']).name] == [f'{name} (3).mp4', f'{name} (4).mp4']


def test_forbidden_characters_are_replaced(home):
    home.load(task(1, seg(1), name='a\\b/c:d*e?f"g<h>i|j'))
    home.run()
    assert home.videos()[0].split('/')[0] == 'a_b_c_d_e_f_g_h_i_j'


def test_folder_with_full_name_is_used(home):
    (home.cfg.download_dir / 'test_twitch TestB_youtube').mkdir()
    home.load(task(1, seg(1), name='test_twitch TestB_youtube'))
    home.run()
    assert home.videos()[0].startswith('test_twitch TestB_youtube/')


def test_folder_with_previous_name_is_renamed(home):
    """Прежние и новые MP4 остаются в одной папке."""
    old = home.cfg.download_dir / 'test_twitch'
    old.mkdir()
    (old / 'старое.mp4').write_bytes(b'x')
    home.load(task(1, seg(1), name='test_twitch test_kick'))
    home.run()
    assert not old.exists() and len(home.videos()) == 2
    assert all(v.startswith('test_twitch test_kick/') for v in home.videos())


def test_longest_previous_name_wins(home):
    for name in ('test_twitch', 'test_twitch b_youtube', 'test'):
        (home.cfg.download_dir / name).mkdir()
    home.load(task(1, seg(1), name='test_twitch b_youtube c_kick'))
    home.run()
    assert (home.cfg.download_dir / 'test_twitch').is_dir() and (home.cfg.download_dir / 'test').is_dir()
    assert not (home.cfg.download_dir / 'test_twitch b_youtube').exists()


def test_similar_name_of_other_streamer_is_not_touched(home):
    """Есть папка test_twitch, собирается видео subtest_twitch: папка первого стримера остаётся, для второго — своя."""
    for name in ('test_twitch', 'subtest_twit', 'subtest_twitch2'):
        (home.cfg.download_dir / name).mkdir()
    home.load(task(1, seg(1), name='subtest_twitch'))
    home.run()
    assert home.videos()[0].startswith('subtest_twitch/')
    assert all((home.cfg.download_dir / n).is_dir() for n in ('test_twitch', 'subtest_twit', 'subtest_twitch2'))


def test_file_with_previous_name_is_not_a_folder(home):
    (home.cfg.download_dir / 'test_twitch').write_bytes(b'x')
    home.load(task(1, seg(1), name='test_twitch b_youtube'))
    home.run()
    assert home.videos()[0].startswith('test_twitch b_youtube/')


def test_folder_with_unfinished_task_is_not_renamed(home):
    """Имя сменилось, а в папке ждёт незаконченное задание. Новый MP4 — в папку с прежним именем, переименует следующее."""
    home.load(task(1, seg(1), rid=57), task(2, seg(2), rid=58, name='test_twitch b_youtube'))
    home.ffmpeg.fail = lambda cmd: f'{os.sep}57{os.sep}' in ' '.join(cmd)
    (home.cfg.download_dir / 'test_twitch').mkdir()
    home.run()
    assert [v.split('/')[0] for v in home.videos()] == ['test_twitch']
    home.ffmpeg.fail = lambda cmd: False
    home.run()
    home.load(task(3, seg(3), rid=59, name='test_twitch b_youtube'))
    home.run()
    assert {v.split('/')[0] for v in home.videos()} == {'test_twitch b_youtube'} and len(home.videos()) == 3


def test_folder_that_cannot_be_renamed(home, monkeypatch):
    """Папка открыта в плеере. Видна ошибка с путём, остальные собираются, это повторяется каждый запуск, попытка не
    считается."""
    folder = home.cfg.download_dir / 'test_twitch'
    folder.mkdir()
    home.load(task(1, seg(1), name='test_twitch b_youtube'), task(2, seg(2), rid=58, name='other'))
    real = Path.rename

    def rename(self, target):
        if self == folder:
            raise PermissionError('занята')
        return real(self, target)
    monkeypatch.setattr(Path, 'rename', rename)
    for _ in range(4):
        home.run()
    assert [(r['build'], r['failed_attempts']) for r in home.rows()] == [(0, 0), (1, 0)] and home.row()['output'] is None
    assert len(home.problems.list()) == 1 and str(folder) in home.problems.list()[0]
    monkeypatch.undo()
    home.run()
    assert home.row()['build'] == 1 and home.problems.list() == []


def test_output_that_cannot_be_written_is_an_attempt(home, monkeypatch):
    home.load(task(1, seg(1)))
    real = home.db.run

    def run(sql, *args):
        if 'SET output' in sql:
            raise RuntimeError('база занята')
        return real(sql, *args)
    monkeypatch.setattr(home.db, 'run', run)
    home.run()
    assert home.row()['failed_attempts'] == 1 and home.ffmpeg.commands == []


def test_missing_folder_is_created_only_for_video(home):
    home.load(task(1, seg(1)))
    home.run()
    assert (home.cfg.download_dir / 'test_twitch').is_dir()


# ================================================================== пункт 6: плейлисты

def lines(text: str) -> list[str]:
    return [x for x in text.splitlines() if x.startswith(('#EXTINF', '#EXT-X-DISC', '#EXT-X-MAP')) or not x.startswith('#')]


def test_ts_playlist(home):
    home.load(task(1, seg(1, duration=2.0), seg(2, duration=1.5)))
    home.run()
    assert lines(home.ffmpeg.playlists[0]['av']) == ['#EXTINF:2.000,', '1.ts', '#EXTINF:1.500,', '2.ts']
    assert home.ffmpeg.playlists[0]['av'].startswith('#EXTM3U') and home.ffmpeg.playlists[0]['av'].rstrip().endswith('#EXT-X-ENDLIST')
    assert home.ffmpeg.inits == [{}]


def test_segments_are_sorted_by_number(home):
    home.load(task(1, seg(3), seg(1), seg(2)))
    home.run()
    assert [x for x in lines(home.ffmpeg.playlists[0]['av']) if x.endswith('.ts')] == ['1.ts', '2.ts', '3.ts']


def test_gap_and_pause_are_discontinuities(home):
    home.load(task(1, seg(1), seg(2), seg(5), seg(6, after_pause=True), seg(9, after_pause=True)))
    home.run()
    assert [x for x in lines(home.ffmpeg.playlists[0]['av']) if not x.startswith('#EXTINF')] == [
        '1.ts', '2.ts', '#EXT-X-DISCONTINUITY', '5.ts', '#EXT-X-DISCONTINUITY', '6.ts', '#EXT-X-DISCONTINUITY', '9.ts']


def test_missing_file_makes_discontinuity(home):
    home.load(task(1, seg(1), seg(2), seg(3)))
    (home.work() / 'av' / '2.ts').unlink()
    home.run()
    assert [x for x in lines(home.ffmpeg.playlists[0]['av']) if not x.startswith('#EXTINF')] == [
        '1.ts', '#EXT-X-DISCONTINUITY', '3.ts']


def test_pause_at_the_first_file(home):
    home.load(task(1, seg(7, after_pause=True), seg(8)))
    home.run()
    assert lines(home.ffmpeg.playlists[0]['av'])[0] == '#EXT-X-DISCONTINUITY'


def av(seq, **kw):
    return [seg(seq, 'video', 'm4s', **kw), seg(seq, 'audio', 'm4s', **kw)]


INIT = {'video': b64(b'video-init'), 'audio': b64(b'audio-init')}


def test_fmp4_with_audio(home):
    home.load(task(1, *av(1), *av(2), init=INIT))
    home.run()
    assert home.ffmpeg.inits == [{'video': b'video-init', 'audio': b'audio-init'}]
    for track in ('video', 'audio'):
        assert lines(home.ffmpeg.playlists[0][track]) == ['#EXT-X-MAP:URI="init.mp4"', '#EXTINF:2.000,', '1.m4s',
                                                          '#EXTINF:2.000,', '2.m4s']
    cmd = home.ffmpeg.commands[0]
    assert [cmd[i + 1] for i, a in enumerate(cmd) if a == '-i'] == [
        str(home.work() / t / 'build.m3u8') for t in ('video', 'audio')]
    assert cmd[cmd.index('-c') + 1] == 'copy' and [cmd[i + 1] for i, a in enumerate(cmd) if a == '-map'] == ['0:v?', '1:a?']


def test_av_fmp4(home):
    home.load(task(1, seg(1, 'av', 'm4s'), init={'av': b64(b'av-init')}))
    home.run()
    cmd = home.ffmpeg.commands[0]
    assert home.ffmpeg.inits == [{'av': b'av-init'}] and [cmd[i + 1] for i, a in enumerate(cmd) if a == '-map'] == ['0:v?', '0:a?']


def test_each_track_has_its_own_numbers(home):
    """У аудио нет номера, который есть у видео. Плейлист каждой дорожки содержит только её файлы."""
    home.load(task(1, *av(1), seg(2, 'video', 'm4s'), *av(3), init=INIT))
    home.run()
    files = {t: [x for x in lines(p) if x.endswith('m4s')] for t, p in home.ffmpeg.playlists[0].items()}
    assert files == {'video': ['1.m4s', '2.m4s', '3.m4s'], 'audio': ['1.m4s', '3.m4s']}


def only_video(home):
    assert list(home.ffmpeg.playlists[0]) == ['video'] and len(home.videos()) == 1
    cmd = home.ffmpeg.commands[0]
    assert [cmd[i + 1] for i, a in enumerate(cmd) if a == '-map'] == ['0:v?']


def test_task_without_audio_segments(home):
    home.load(task(1, seg(1, 'video', 'm4s'), init={'video': INIT['video']}))
    home.run()
    only_video(home)


def test_no_audio_files_on_disk(home):
    home.load(task(1, *av(1), init=INIT))
    (home.work() / 'audio' / '1.m4s').unlink()
    home.run()
    only_video(home)


def test_no_audio_init(home):
    """В задании нет начального файла audio. MP4 собирается без звука."""
    home.load(task(1, *av(1), init={'video': INIT['video']}))
    home.run()
    only_video(home)


def test_ts_audio_needs_no_init(home):
    home.load(task(1, seg(1, 'video', 'm4s'), seg(1, 'audio', 'ts'), init={'video': INIT['video']}))
    home.run()
    assert sorted(home.ffmpeg.playlists[0]) == ['audio', 'video'] and '#EXT-X-MAP' not in home.ffmpeg.playlists[0]['audio']


@pytest.mark.parametrize('track', ['video', 'av'])
def test_no_video_init_is_an_error(home, track):
    home.load(task(1, seg(1, track, 'm4s'), init={'audio': INIT['audio']}))
    home.run()
    assert home.row()['failed_attempts'] == 1 and home.ffmpeg.commands == [] and home.row()['error']


def test_files_of_previous_piece_are_replaced(home):
    """В папке лежат init.mp4 и build.m3u8 прошлого куска. Home заменяет их."""
    home.load(task(1, *av(1), init=INIT))
    for track in ('video', 'audio'):
        (home.work() / track / 'init.mp4').write_bytes(b'old and much longer init file')
        (home.work() / track / 'build.m3u8').write_text('старый плейлист' * 100, encoding='utf-8')
    home.run()
    assert home.ffmpeg.inits == [{'video': b'video-init', 'audio': b'audio-init'}]
    assert all('старый' not in p for p in home.ffmpeg.playlists[0].values())


def test_old_audio_playlist_is_not_used(home):
    """В прошлом куске звук был, в этом его нет. Старый audio/build.m3u8 FFmpeg не получает."""
    home.load(task(1, seg(1, 'video', 'm4s'), init={'video': INIT['video']}))
    old = home.work() / 'audio' / 'build.m3u8'
    old.parent.mkdir(parents=True)
    old.write_text('старый', encoding='utf-8')
    home.run()
    only_video(home)


def test_ts_track_ignores_old_init_file(home):
    home.load(task(1, seg(1)))
    (home.work() / 'av' / 'init.mp4').write_bytes(b'old')
    home.run()
    assert '#EXT-X-MAP' not in home.ffmpeg.playlists[0]['av']


@pytest.mark.parametrize('name', ['init.mp4', 'build.m3u8'])
def test_unwritable_playlist_is_an_attempt(home, name):
    home.load(task(1, seg(1, 'video', 'm4s'), init={'video': INIT['video']}))
    (home.work() / 'video' / name).mkdir()
    home.run()
    assert home.row()['failed_attempts'] == 1 and home.ffmpeg.commands == []


def test_tasks_of_one_record_are_built_in_any_order(home):
    """Начальный файл каждого задания лежит в его строке, поэтому они собираются в любом порядке."""
    first = task(1, seg(1, 'video', 'm4s'), init={'video': b64(b'first')})
    second = task(2, seg(2, 'video', 'm4s'), init={'video': b64(b'second')}, kind='last')
    home.load(first, second)
    home.ffmpeg.fail = lambda cmd: len(home.ffmpeg.commands) == 1
    home.run()
    home.run()
    assert [i['video'] for i in home.ffmpeg.inits] == [b'first', b'second', b'first'] and home.rows() == []


# ================================================================== пункт 7: временный файл

def test_temporary_file_is_next_to_output(home):
    home.load(task(1, seg(1)))
    home.run()
    tmp = Path(home.ffmpeg.commands[0][-1])
    assert tmp.name.endswith('.part.mp4') and tmp.parent == home.cfg.download_dir / 'test_twitch' and not tmp.exists()


def test_video_that_cannot_be_renamed_is_an_attempt(home, monkeypatch):
    home.load(task(1, seg(1)))
    real = Path.replace
    monkeypatch.setattr(Path, 'replace', lambda self, t: (_ for _ in ()).throw(OSError('диск')) if self.name.endswith('.part.mp4')
                        else real(self, t))
    home.run()
    assert home.row()['failed_attempts'] == 1 and (home.work() / 'av' / '1.ts').exists()
    assert list(home.cfg.download_dir.rglob('*.part.mp4')) == []


# ================================================================== пункт 8: исходники куска

def test_only_files_of_the_piece_are_removed(home):
    home.load(task(1, seg(1), seg(2)))
    home.files(seg(3))
    part = home.work() / 'av' / '4.ts.part'
    part.write_bytes(b'x')
    home.run()
    assert sorted(p.name for p in (home.work() / 'av').iterdir()) == ['3.ts', '4.ts.part', 'build.m3u8']
    assert home.row()['build'] == 1


def test_source_that_cannot_be_removed(home, monkeypatch):
    """Файл не удалился: MP4 уже сохранён, повтор удаляет исходники без второй сборки."""
    home.load(task(1, seg(1), seg(2)))
    real, locked = Path.unlink, [True]

    def unlink(self, *a, **kw):
        if self.name == '2.ts' and locked[0]:
            raise PermissionError('занят')
        return real(self, *a, **kw)
    monkeypatch.setattr(Path, 'unlink', unlink)
    home.run()
    assert (home.row()['build'], home.row()['failed_attempts']) == (0, 1) and len(home.videos()) == 1
    locked[0] = False
    home.run()
    assert home.row()['build'] == 1 and len(home.ffmpeg.commands) == 1 and not (home.work() / 'av' / '2.ts').exists()


# ================================================================== пункт 9: закрыть завершённые записи

def test_last_closes_record(home):
    """last собрано и незаконченных нет. Удалены папка записи с init.mp4 и build.m3u8 и строки заданий записи."""
    home.load(task(1, seg(1)), task(2, seg(2), kind='last'))
    home.run()
    assert not home.work().exists() and home.rows() == [] and len(home.videos()) == 2


def test_record_in_progress_is_kept(home):
    home.load(task(1, seg(1)))
    home.run()
    assert home.work().exists() and len(home.rows()) == 1


def test_postponed_task_holds_the_folder(home):
    """last собрано, а более раннее задание отложено после ошибок. Папка остаётся, пока не выполнится и оно."""
    home.load(task(1, seg(1)), task(2, seg(2), kind='last'))
    home.ffmpeg.fail = lambda cmd: '1.ts' in home.ffmpeg.playlists[-1]['av']
    for _ in range(4):
        home.run()
    assert [(r['build'], r['failed_attempts']) for r in home.rows()] == [(0, 3), (1, 0)] and home.work().exists()
    home.ffmpeg.fail = lambda cmd: False
    home.again()
    home.run()
    assert home.rows() == [] and not home.work().exists()


def test_clean_removes_folder_without_build(home):
    """Пришло clean записи без начального файла. Папка с её сегментами удаляется без сборки."""
    home.files(seg(1, 'video', 'm4s'))
    home.load(task(1, kind='clean'))
    home.run()
    assert not home.work().exists() and home.rows() == [] and home.ffmpeg.commands == []


def test_clean_without_folder(home):
    home.load(task(1, kind='clean'))
    home.run()
    assert home.rows() == []


def test_clean_waits_for_earlier_builds(home):
    home.load(task(1, seg(1)), task(2, kind='clean'))
    home.ffmpeg.fail = lambda cmd: True
    home.run()
    assert len(home.rows()) == 2 and (home.work() / 'av' / '1.ts').exists()
    home.ffmpeg.fail = lambda cmd: False
    home.run()
    assert home.rows() == [] and not home.work().exists() and len(home.videos()) == 1


def test_busy_folder_is_removed_by_next_run(home, monkeypatch, caplog):
    """Пришло clean, а сегмент этой записи ещё качается и папка занята. Папку удаляет следующий запуск."""
    home.files(seg(1))
    home.load(task(1, kind='clean'))
    real = shutil.rmtree

    def busy(path, *a, **kw):
        raise PermissionError('занята')
    monkeypatch.setattr('cam_recorder_home.build.shutil.rmtree', busy)
    home.run()
    assert len(home.rows()) == 1 and home.work().exists() and 'занята' in caplog.text
    monkeypatch.setattr('cam_recorder_home.build.shutil.rmtree', real)
    home.run()
    assert home.rows() == [] and not home.work().exists()


def test_close_waits_for_disk(home):
    home.load(task(1, kind='clean'))
    away = home.cfg.download_dir.with_name('отключён')
    home.cfg.download_dir.rename(away)
    home.run()
    assert len(home.rows()) == 1
    away.rename(home.cfg.download_dir)
    home.run()
    assert home.rows() == []


def test_records_are_closed_separately(home):
    home.load(task(1, seg(1), rid=57, kind='last'), task(2, seg(1), rid=58))
    home.run()
    assert not home.work(57).exists() and home.work(58).exists() and [r['record_id'] for r in home.rows()] == [58]


def test_same_record_number_in_other_folder_is_another_group(home):
    """Группы — по work_dir: записи старой и новой базы Recorder с одним номером не смешиваются."""
    home.load(task(1, seg(1), kind='build', uuid=UUID), task(2, seg(1), kind='last', uuid=UUID2))
    home.run()
    assert home.work(57, UUID).exists() and not home.work(57, UUID2).exists() and len(home.rows()) == 1


def test_other_records_of_streamer_are_kept(home):
    home.files(seg(5), rid=60)
    home.load(task(1, seg(1), kind='last'))
    home.run()
    assert (home.work(60) / 'av' / '5.ts').exists()


def test_download_works_while_video_is_built(home):
    """Скачивание и сборка не ждут друг друга: во время FFmpeg сегмент скачивается и пополнение идёт."""
    home.load(task(1, seg(1)))
    item = home.start(home.item(9, rid=57, track='av', ext='ts'))
    home.fake.set(f'GET {item.url}', (200, b'new'))
    home.fake.set('POST /v1/segments/queue', (200, {'records': [], 'segments': []}))
    done = threading.Event()

    def during(cmd):
        t = threading.Thread(target=lambda: (home.syncer.download_item(item), home.syncer.refill(), done.set()))
        t.start()
        assert done.wait(5)
    home.ffmpeg.before = during
    home.run()
    assert item.path.read_bytes() == b'new' and len(home.videos()) == 1


def test_time_helper():
    assert local(at(0)).utcoffset() is not None and time.monotonic() > 0
