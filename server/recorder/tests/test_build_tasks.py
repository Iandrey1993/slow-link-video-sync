"""Создание заданий на сборку: проход по записям (functions/create-build-tasks.md)."""
import base64
from datetime import timedelta

import pytest

from app.build_tasks import BuildTasks
from helpers_recorder import (NOW, UUID, add_record, add_segment, ago, init_bytes, make_cfg, put_file, segments,
                              streamer_with_record, tasks)

FRESH = ago(minutes=1)          # сохранён минуту назад: до RECORD_SETTLE_TIME
OLD = ago(minutes=3)            # сохранён ровно RECORD_SETTLE_TIME назад


def build(cfg, db) -> BuildTasks:
    return BuildTasks(cfg, db, clock=lambda: NOW)


def go(cfg, db):
    assert build(cfg, db).run_pass()
    return tasks(db)


def record(db, *, tracks='av', finished=None, status=None):
    return streamer_with_record(db, tracks=tracks, status=status or ('FINISHED' if finished else 'RECORDING'),
                                finished=finished)[2]


def fill(db, rid, numbers, **kw):
    for seq in numbers:
        add_segment(db, rid, seq, **kw)


def piece(task) -> list[tuple]:
    return [(s['track'], s['seq']) for s in task['segments']]


def seqs(task, track='av') -> list[int]:
    return [s['seq'] for s in task['segments'] if s['track'] == track]


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


@pytest.fixture
def hour(tmp_path):
    """Кусок в 10 секунд: пять сегментов по 2 секунды."""
    return make_cfg(tmp_path, piece_max=10)


# ------------------------------------------------------------------ пункты 5–7: длительность и поля задания

def test_piece_of_piece_max(hour, db):
    """Запись идёт, скачано больше куска. Создано задание на первый кусок, хвост ждёт."""
    rid = record(db)
    fill(db, rid, range(1, 8), created=OLD)
    made = go(hour, db)
    assert [(t['type'], seqs(t)) for t in made] == [('build', [1, 2, 3, 4, 5])]
    assert db.one('SELECT last_task_seq FROM record')['last_task_seq'] == 5
    assert segments(db, rid) == list(range(1, 8))            # строки остаются до last или clean


def test_default_hour(cfg, db):
    rid = record(db)
    fill(db, rid, range(1, 1951), created=OLD)               # 65 минут по 2 секунды
    made = go(cfg, db)
    assert len(made) == 1 and (seqs(made[0])[0], seqs(made[0])[-1]) == (1, 1800)


def test_task_fields(hour, db):
    rid = record(db)
    fill(db, rid, range(1, 6), created=OLD)
    db.run('UPDATE segment SET after_pause = 1, duration = 2.5 WHERE seq = 3')
    task = go(hour, db)[0]
    assert {k: task[k] for k in ('record_id', 'type', 'streamer_name', 'site', 'streamer_temp_path_id', 'init')} == {
        'record_id': rid, 'type': 'build', 'streamer_name': 'test_twitch', 'site': 'Twitch',
        'streamer_temp_path_id': UUID, 'init': {}}
    assert task['segments'][2] == {'track': 'av', 'seq': 3, 'ext': 'ts', 'duration': 2.5, 'created_at': OLD,
                                   'after_pause': True}


def test_segment_that_reaches_the_limit_is_in_the_piece(hour, db):
    rid = record(db)
    fill(db, rid, range(1, 5), duration=3.0, created=OLD)    # 3, 6, 9, 12 секунд
    assert seqs(go(hour, db)[0]) == [1, 2, 3, 4]


def test_fractional_durations(tmp_path, db):
    rid = record(db)
    fill(db, rid, range(1, 11), duration=0.1, created=OLD)
    assert seqs(go(make_cfg(tmp_path, piece_max=1), db)[0]) == list(range(1, 11))


def test_several_pieces_in_one_pass(hour, db):
    """Скачаны три часа разом. Один запуск создаёт три задания подряд."""
    rid = record(db)
    fill(db, rid, range(1, 17), created=OLD)
    assert [seqs(t) for t in go(hour, db)] == [[1, 2, 3, 4, 5], [6, 7, 8, 9, 10], [11, 12, 13, 14, 15]]


def test_next_pass_continues_after_last_task(hour, db):
    """Home подтвердил задание первого часа, строки build_task уже нет. Второй час — после record.last_task_seq."""
    rid = record(db)
    fill(db, rid, range(1, 6), created=OLD)
    go(hour, db)
    db.run('DELETE FROM build_task')
    fill(db, rid, range(6, 11), created=OLD)
    assert [seqs(t) for t in go(hour, db)] == [[6, 7, 8, 9, 10]]


def test_pass_continues_after_crash_between_tasks(hour, db, monkeypatch):
    """Recorder упал между заданиями. После запуска проход продолжает после record.last_task_seq."""
    rid = record(db)
    fill(db, rid, range(1, 11), created=OLD)
    maker = build(hour, db)
    real, calls = maker._insert, []

    def insert(*a, **kw):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError('упал')
        return real(*a, **kw)
    monkeypatch.setattr(maker, '_insert', insert)
    maker.run_pass()
    assert len(tasks(db)) == 1
    assert [seqs(t) for t in go(hour, db)] == [[1, 2, 3, 4, 5], [6, 7, 8, 9, 10]]


def test_gap_and_pause_add_nothing_and_do_not_cut(hour, db):
    """Пропущенный номер и пауза длительности не добавляют и кусок не делят."""
    rid = record(db)
    fill(db, rid, [1, 2, 7, 8], created=OLD)
    add_segment(db, rid, 9, created=OLD, after_pause=1)
    assert [seqs(t) for t in go(hour, db)] == [[1, 2, 7, 8, 9]]


def test_segments_are_ordered_by_track_and_number(hour, db):
    rid = record(db, tracks='video,audio')
    for seq in (5, 3, 1, 4, 2):
        add_segment(db, rid, seq, track='video', created=OLD)
        add_segment(db, rid, seq, track='audio', created=OLD)
    assert piece(go(hour, db)[0]) == [('audio', n) for n in range(1, 6)] + [('video', n) for n in range(1, 6)]


def test_limit_counts_main_track_only(hour, db):
    rid = record(db, tracks='video,audio')
    fill(db, rid, range(1, 6), track='video', created=OLD)
    fill(db, rid, range(1, 9), track='audio', duration=50, created=OLD)
    assert piece(go(hour, db)[0]) == [('audio', n) for n in range(1, 6)] + [('video', n) for n in range(1, 6)]


# ------------------------------------------------------------------ граница по высоте

def test_height_change_cuts(cfg, db):
    """Смена высоты с 720 на 1080 на №43. Кусок заканчивается на №42."""
    rid = record(db)
    fill(db, rid, range(1, 43), height=720, created=OLD)
    fill(db, rid, range(43, 46), height=1080, created=OLD)
    made = go(cfg, db)
    assert len(made) == 1 and seqs(made[0]) == list(range(1, 43))


def test_unknown_height_does_not_cut(cfg, db):
    rid = record(db)
    for seq, height in enumerate((720, 0, 720, 0, 0), 1):
        add_segment(db, rid, seq, height=height, created=OLD)
    assert go(cfg, db) == []


def test_known_height_is_compared_with_previous_known(cfg, db):
    rid = record(db)
    for seq, height in enumerate((720, 0, 0, 1080, 1080), 1):
        add_segment(db, rid, seq, height=height, created=OLD)
    assert [seqs(t) for t in go(cfg, db)] == [[1, 2, 3]]


def test_earliest_boundary_wins(hour, db):
    rid = record(db)
    fill(db, rid, range(1, 4), height=720, created=OLD)
    fill(db, rid, range(4, 10), height=1080, created=OLD)
    assert [seqs(t) for t in go(hour, db)] == [[1, 2, 3], [4, 5, 6, 7, 8]]


# ------------------------------------------------------------------ граница по начальному файлу

def fmp4(db, cfg, rid, rows, files):
    """rows — {дорожка: [(номер, имя файла)]}, files — {(дорожка, имя): содержимое}."""
    for track, items in rows.items():
        for seq, name in items:
            add_segment(db, rid, seq, track=track, ext='m4s', init=name, created=OLD)
    for (track, name), data in files.items():
        put_file(cfg, rid, track, name, data)


@pytest.mark.parametrize('tail', [b'', b'garbage after moov'], ids=['no-tail', 'trailing-garbage'])
def test_other_codec_cuts_both_tracks(cfg, db, tail):
    """С №4 другой начальный файл видео, параметры кодека другие. Кусок заканчивается на №3 на обеих дорожках."""
    rid = record(db, tracks='video,audio')
    fmp4(db, cfg, rid, {'video': [(n, 'init_1.mp4' if n < 4 else 'init_4.mp4') for n in range(1, 8)],
                        'audio': [(n, 'init_1.mp4') for n in range(1, 8)]},
         {('video', 'init_1.mp4'): init_bytes(b'A'), ('video', 'init_4.mp4'): init_bytes(b'B') + tail,
          ('audio', 'init_1.mp4'): init_bytes(b'S')})
    made = go(cfg, db)
    assert [piece(t) for t in made] == [[('audio', n) for n in (1, 2, 3)] + [('video', n) for n in (1, 2, 3)]]
    assert made[0]['init'] == {'video': b64(init_bytes(b'A')), 'audio': b64(init_bytes(b'S'))}


def test_audio_codec_cuts_too(cfg, db):
    rid = record(db, tracks='video,audio')
    fmp4(db, cfg, rid, {'video': [(n, 'init_1.mp4') for n in range(1, 6)],
                        'audio': [(n, 'init_1.mp4' if n < 3 else 'init_3.mp4') for n in range(1, 6)]},
         {('video', 'init_1.mp4'): init_bytes(b'A'), ('audio', 'init_1.mp4'): init_bytes(b'S'),
          ('audio', 'init_3.mp4'): init_bytes(b'T')})
    assert piece(go(cfg, db)[0]) == [('audio', 1), ('audio', 2), ('video', 1), ('video', 2)]


def test_new_name_with_same_codec_does_not_cut(hour, db):
    """С №4 новое имя и другие времена. Кусок целый, в init лежит первый по номеру файл."""
    rid = record(db)
    first = init_bytes(b'A')
    second = init_bytes(b'A', creation_time=3_900_000_000, modification_time=3_900_000_001)
    fmp4(db, hour, rid, {'av': [(n, 'init_1.mp4' if n < 4 else 'init_4.mp4') for n in range(1, 6)]},
         {('av', 'init_1.mp4'): first, ('av', 'init_4.mp4'): second})
    made = go(hour, db)
    assert [seqs(t) for t in made] == [[1, 2, 3, 4, 5]] and made[0]['init'] == {'av': b64(first)}


def test_new_media_timescale_cuts_with_same_codec(cfg, db):
    rid = record(db)
    first, second = init_bytes(b'A', timescale=90_000), init_bytes(b'A', timescale=48_000)
    fmp4(db, cfg, rid, {'av': [(n, 'init_1.mp4' if n < 4 else 'init_4.mp4') for n in range(1, 6)]},
         {('av', 'init_1.mp4'): first, ('av', 'init_4.mp4'): second})
    made = go(cfg, db)
    assert [seqs(t) for t in made] == [[1, 2, 3]] and made[0]['init'] == {'av': b64(first)}


@pytest.mark.parametrize('unusable', [None, b'broken'])
def test_unusable_file_is_not_compared(cfg, db, unusable):
    """Пропущенный или нечитаемый файл в сравнении пропускается."""
    rid = record(db)
    files = {('av', 'init_1.mp4'): init_bytes(b'A'), ('av', 'init_3.mp4'): init_bytes(b'B')}
    if unusable is not None:
        files['av', 'init_2.mp4'] = unusable
    fmp4(db, cfg, rid, {'av': [(1, 'init_1.mp4'), (2, 'init_2.mp4'), (3, 'init_3.mp4')]}, files)
    db.run("UPDATE record SET status = 'FINISHED', finished_at = ?", FRESH)
    maker = build(cfg, db)
    rows = db.all('SELECT * FROM segment ORDER BY seq')
    assert maker.boundary(rid, rows) == 2


# ------------------------------------------------------------------ пункт 6: готов ли кусок

def test_not_downloaded_segment_holds_the_piece(hour, db):
    """В середине куска один сегмент не скачан на ПК. Задания нет, другие записи от этого не ждут."""
    rid = record(db)
    fill(db, rid, range(1, 8), created=OLD)
    db.run('UPDATE segment SET downloaded = 0 WHERE seq = 3')
    other = record(db)
    fill(db, other, range(1, 8), created=OLD)
    assert [t['record_id'] for t in go(hour, db)] == [other]


def test_marks_come_in_any_order(hour, db):
    """Home прислал отметки №5, потом №2. Следующий запуск видит кусок целиком."""
    rid = record(db)
    fill(db, rid, range(1, 6), created=OLD)
    db.run('UPDATE segment SET downloaded = 0 WHERE seq = 2')
    assert go(hour, db) == []
    db.run('UPDATE segment SET downloaded = 1 WHERE seq = 2')
    assert [seqs(t) for t in go(hour, db)] == [[1, 2, 3, 4, 5]]


def test_fresh_boundary_waits_for_earlier_numbers(hour, db):
    """№5 набрал кусок и сохранён минуту назад, №2 ещё качается с сайта. Задания нет."""
    rid = record(db)
    fill(db, rid, [1, 3, 4, 5, 6], created=FRESH)
    assert go(hour, db) == []


@pytest.mark.parametrize('arrived', [True, False])
def test_after_settle_time_piece_is_made_with_or_without_late_number(hour, db, arrived):
    """Через три минуты №2 скачан или брошен, задание создаётся с ним или без него."""
    rid = record(db)
    fill(db, rid, [1, 3, 4, 5, 6], created=FRESH)
    assert go(hour, db) == []
    if arrived:
        add_segment(db, rid, 2, created=ago(seconds=10))
    later = BuildTasks(hour, db, clock=lambda: NOW + timedelta(minutes=2))
    assert later.run_pass()
    assert [seqs(t) for t in tasks(db)] == [[1, 2, 3, 4, 5] if arrived else [1, 3, 4, 5, 6]]


def test_later_segment_older_than_settle_time_is_enough(hour, db):
    """Нужен сегмент не раньше границы, у которого прошло RECORD_SETTLE_TIME: подойдёт и следующий за границей."""
    rid = record(db)
    fill(db, rid, range(1, 6), created=FRESH)
    assert go(hour, db) == []
    add_segment(db, rid, 6, created=OLD)
    assert [seqs(t) for t in go(hour, db)] == [[1, 2, 3, 4, 5]]


def test_every_track_needs_a_settled_segment(hour, db):
    """Час видео скачан, а звук дошёл только до №4. Задания нет, пока не появится сегмент звука не раньше №5."""
    rid = record(db, tracks='video,audio')
    fill(db, rid, range(1, 8), track='video', created=OLD)
    fill(db, rid, range(1, 5), track='audio', created=OLD)
    assert go(hour, db) == []
    add_segment(db, rid, 5, track='audio', created=OLD, downloaded=0)
    assert go(hour, db) == []                                # звук №5 ещё не скачан на ПК
    db.run('UPDATE segment SET downloaded = 1')
    assert [len(t['segments']) for t in go(hour, db)] == [10]


def test_settled_audio_may_be_beyond_the_piece(hour, db):
    rid = record(db, tracks='video,audio')
    fill(db, rid, range(1, 6), track='video', created=OLD)
    fill(db, rid, [1, 2, 3], track='audio', created=OLD)
    add_segment(db, rid, 9, track='audio', created=OLD, downloaded=0)
    assert piece(go(hour, db)[0]) == [('audio', n) for n in (1, 2, 3)] + [('video', n) for n in range(1, 6)]


def test_finished_recently_still_waits(hour, db):
    """Завершена меньше RECORD_SETTLE_TIME назад — действуют условия идущей записи."""
    rid = record(db, finished=FRESH)
    fill(db, rid, range(1, 6), created=FRESH)
    assert go(hour, db) == []


def test_paused_record_gets_pieces(hour, db):
    rid = record(db, status='PAUSED')
    fill(db, rid, range(1, 7), created=OLD)
    assert [seqs(t) for t in go(hour, db)] == [[1, 2, 3, 4, 5]]


def test_missing_init_holds_piece_while_recording(hour, db):
    """Запись идёт, init_4.mp4 не скачался. Кусок с №4 и всё после него ждёт файла или конца записи."""
    rid = record(db)
    fmp4(db, hour, rid, {'av': [(n, 'init_1.mp4' if n < 6 else 'init_6.mp4') for n in range(1, 16)]},
         {('av', 'init_1.mp4'): init_bytes(b'A')})
    assert [seqs(t) for t in go(hour, db)] == [[1, 2, 3, 4, 5]]
    put_file(hour, rid, 'av', 'init_6.mp4', init_bytes(b'A'))
    assert [seqs(t) for t in go(hour, db)][1:] == [[6, 7, 8, 9, 10], [11, 12, 13, 14, 15]]


def test_missing_init_of_audio_holds_piece_while_recording(hour, db):
    rid = record(db, tracks='video,audio')
    fmp4(db, hour, rid, {'video': [(n, 'init_1.mp4') for n in range(1, 6)], 'audio': [(n, 'init_1.mp4') for n in range(1, 6)]},
         {('video', 'init_1.mp4'): init_bytes(b'A')})
    assert go(hour, db) == []


def test_no_video_init_while_recording_creates_nothing(hour, db):
    """Проверки пунктов 3 и 4 — только у давно завершённых: начальный файл ещё может прийти."""
    rid = record(db)
    fmp4(db, hour, rid, {'av': [(n, 'init_1.mp4') for n in range(1, 16)]}, {})
    assert go(hour, db) == []
    db.run("UPDATE record SET status = 'FINISHED', finished_at = ?", ago(minutes=1))
    assert go(hour, db) == [] and db.one('SELECT COUNT(*) AS n FROM record')['n'] == 1


# ------------------------------------------------------------------ пункты 3 и 4: начальные файлы завершённой записи

def test_clean_when_no_video_init(hour, db):
    """Запись fMP4 завершена три минуты назад, начального файла видео нет. Создано одно clean, запись и папка
    удалены сразу, даже если Home скачал не всё."""
    rid = record(db, tracks='video,audio', finished=ago(minutes=3))
    fmp4(db, hour, rid, {'video': [(n, 'init_1.mp4') for n in range(1, 16)], 'audio': [(1, 'init_1.mp4')]},
         {('audio', 'init_1.mp4'): init_bytes(b'S')})
    db.run('UPDATE segment SET downloaded = 0')
    put_file(hour, rid, 'video', '15.m4s')
    made = go(hour, db)
    assert [(t['type'], t['init'], t['segments'], t['record_id'], t['streamer_name'], t['site'], t['streamer_temp_path_id'])
            for t in made] == [('clean', {}, [], rid, 'test_twitch', 'Twitch', UUID)]
    assert db.all('SELECT * FROM record') == [] and segments(db, rid) == []
    assert not (hour.segments_dir / str(rid)).exists()


def test_other_files_are_not_init(hour, db):
    rid = record(db, finished=ago(minutes=5))
    fmp4(db, hour, rid, {'av': [(1, 'init_1.mp4')]}, {('av', 'init_1.mp4.part'): b'x', ('av', 'init.mp4'): b'x',
                                                      ('av', '1.m4s'): b'x'})
    assert [t['type'] for t in go(hour, db)] == ['clean']


def test_missing_init_is_replaced_with_previous(hour, db):
    """Есть init_1.mp4 и init_9.mp4, init_7.mp4 так и нет. Сегменты с ним получают init_1.mp4, задания — сразу на всё."""
    rid = record(db, finished=ago(minutes=3))
    names = {n: 'init_1.mp4' if n < 7 else 'init_7.mp4' if n < 9 else 'init_9.mp4' for n in range(1, 13)}
    fmp4(db, hour, rid, {'av': list(names.items())},
         {('av', 'init_1.mp4'): init_bytes(b'A'), ('av', 'init_9.mp4'): init_bytes(b'B')})
    made = go(hour, db)
    assert [(t['type'], seqs(t), t['init']['av']) for t in made] == [
        ('build', [1, 2, 3, 4, 5], b64(init_bytes(b'A'))), ('build', [6, 7, 8], b64(init_bytes(b'A'))),
        ('last', [9, 10, 11, 12], b64(init_bytes(b'B')))]


def test_replacement_takes_the_nearest_previous(hour, db):
    rid = record(db, finished=ago(minutes=3))
    fmp4(db, hour, rid, {'av': [(1, 'init_1.mp4'), (3, 'init_3.mp4'), (5, 'init_5.mp4')]},
         {('av', 'init_1.mp4'): init_bytes(b'A'), ('av', 'init_3.mp4'): init_bytes(b'A')})
    maker = build(hour, db)
    maker.replace_missing_inits(db.one('SELECT * FROM record'))
    assert [r['init_file'] for r in db.all('SELECT init_file FROM segment ORDER BY seq')] == [
        'init_1.mp4', 'init_3.mp4', 'init_3.mp4']


def test_replacement_takes_next_when_no_previous(hour, db):
    """Из начальных файлов скачан только более поздний. Все более ранние сегменты получают его, наименьший из больших."""
    rid = record(db, finished=ago(minutes=3))
    fmp4(db, hour, rid, {'av': [(1, 'init_1.mp4'), (2, 'init_1.mp4')]},
         {('av', 'init_20.mp4'): init_bytes(b'B'), ('av', 'init_9.mp4'): init_bytes(b'A')})
    made = go(hour, db)
    assert [(t['type'], t['init']['av']) for t in made] == [('last', b64(init_bytes(b'A')))]


def test_replacement_is_by_track(hour, db):
    """Имеющийся файл той же дорожки; нет ни одного у звука — строка не меняется, в init только video."""
    rid = record(db, tracks='video,audio', finished=ago(minutes=3))
    fmp4(db, hour, rid, {'video': [(1, 'init_1.mp4'), (2, 'init_2.mp4')], 'audio': [(1, 'init_1.mp4')]},
         {('video', 'init_1.mp4'): init_bytes(b'A')})
    made = go(hour, db)
    assert [t['type'] for t in made] == ['last'] and made[0]['init'] == {'video': b64(init_bytes(b'A'))}
    assert piece(made[0]) == [('audio', 1), ('video', 1), ('video', 2)]


def test_replacement_touches_only_rows_after_last_task(hour, db):
    rid = record(db, finished=ago(minutes=3))
    fmp4(db, hour, rid, {'av': [(1, 'init_1.mp4'), (5, 'init_5.mp4')]}, {('av', 'init_3.mp4'): init_bytes(b'A')})
    db.run('UPDATE record SET last_task_seq = 2')
    build(hour, db).replace_missing_inits(db.one('SELECT * FROM record'))
    assert [r['init_file'] for r in db.all('SELECT init_file FROM segment ORDER BY seq')] == ['init_1.mp4', 'init_3.mp4']


def test_init_is_first_existing_by_number(hour, db):
    """build_task.init — содержимое первого по seq имеющегося файла дорожки."""
    rid = record(db, tracks='video', finished=ago(minutes=3))
    fmp4(db, hour, rid, {'video': [(1, 'init_1.mp4'), (2, 'init_2.mp4')]},
         {('video', 'init_1.mp4'): init_bytes(b'A'), ('video', 'init_2.mp4'): init_bytes(b'A', modification_time=0)})
    assert go(hour, db)[0]['init'] == {'video': b64(init_bytes(b'A'))}


# ------------------------------------------------------------------ пункт 8: последний кусок

def test_last_piece_after_settle_time(hour, db):
    rid = record(db, finished=ago(minutes=3))
    fill(db, rid, range(1, 8), created=FRESH)                # возраст сегментов у завершённой не важен
    made = go(hour, db)
    assert [(t['type'], seqs(t)) for t in made] == [('build', [1, 2, 3, 4, 5]), ('last', [6, 7])]
    assert db.all('SELECT * FROM record') == [] and segments(db, rid) == []


def test_tail_waits_for_settle_time(hour, db):
    rid = record(db, finished=ago(minutes=2, seconds=59))
    fill(db, rid, [1, 2], created=OLD)
    assert go(hour, db) == []


def test_tail_of_active_record_waits(hour, db):
    rid = record(db)
    fill(db, rid, [1, 2], created=OLD)
    assert go(hour, db) == []


def test_tail_waits_for_home(hour, db):
    """Синхронизация выключена, запись завершена. Запись остаётся на сервере, пока остаток не скачают."""
    rid = record(db, finished=ago(hours=5))
    fill(db, rid, [1, 2], created=OLD)
    db.run('UPDATE segment SET downloaded = 0 WHERE seq = 2')
    folder = put_file(hour, rid, 'av', '2.ts').parent
    assert go(hour, db) == [] and folder.exists()
    assert db.one('SELECT COUNT(*) AS n FROM record')['n'] == 1


def test_audio_after_last_frame_goes_to_last(hour, db):
    """У видео последний №3, у звука №5. Звук №4–5 входит в задание last."""
    rid = record(db, tracks='video,audio', finished=ago(minutes=3))
    fill(db, rid, [1, 2, 3], track='video')
    fill(db, rid, [1, 2, 3, 4, 5], track='audio')
    made = go(hour, db)
    assert [t['type'] for t in made] == ['last']
    assert seqs(made[0], 'audio') == [1, 2, 3, 4, 5] and seqs(made[0], 'video') == [1, 2, 3]


def test_piece_on_exact_boundary_then_clean(hour, db):
    """Последний кусок ровно закончился на границе и ушёл как build. После завершения создаётся clean."""
    rid = record(db, finished=ago(minutes=3))
    fill(db, rid, range(1, 6))
    assert [(t['type'], seqs(t)) for t in go(hour, db)] == [('build', [1, 2, 3, 4, 5]), ('clean', [])]
    assert db.all('SELECT * FROM record') == []


def test_record_without_segments_is_cleaned(hour, db):
    """У завершённой записи удалена последняя оставшаяся строка. Следующий проход создаёт clean."""
    record(db, finished=ago(minutes=3))
    assert [t['type'] for t in go(hour, db)] == ['clean'] and db.all('SELECT * FROM record') == []


def test_record_of_deleted_streamer_is_finished_as_usual(hour, db):
    """Стримера удалили до первого задания на сборку: задание собирается по полям записи."""
    rid = record(db, finished=ago(minutes=3))
    fill(db, rid, [1, 2])
    db.run('DELETE FROM channel')
    db.run('DELETE FROM streamer')
    made = go(hour, db)
    assert [(t['type'], t['streamer_name'], t['site'], t['streamer_temp_path_id']) for t in made] == [
        ('last', 'test_twitch', 'Twitch', UUID)]


def test_tasks_stay_when_record_is_gone(hour, db):
    """Создано last, Home выключен. Записи, сегментов и папки на сервере уже нет, задания ждут Home."""
    rid = record(db, finished=ago(minutes=3))
    fill(db, rid, range(1, 8))
    put_file(hour, rid, 'av', '1.ts')
    go(hour, db)
    assert [t['type'] for t in go(hour, db)] == ['build', 'last']
    assert not (hour.segments_dir / str(rid)).exists()


def test_last_is_atomic(hour, db, monkeypatch):
    """Вставка last и удаление записи — одной транзакцией."""
    rid = record(db, finished=ago(minutes=3))
    fill(db, rid, [1, 2])
    real = db.run

    def broken(sql, *args):
        if sql.startswith('DELETE FROM record'):
            raise RuntimeError('сбой')
        return real(sql, *args)
    monkeypatch.setattr(db, 'run', broken)
    build(hour, db).run_pass()
    monkeypatch.undo()
    assert tasks(db) == [] and segments(db, rid) == [1, 2]


# ------------------------------------------------------------------ пункт 1: проход

def test_records_are_processed_in_order(hour, db):
    rids = [record(db, finished=ago(minutes=3)) for _ in range(3)]
    for rid in reversed(rids):
        fill(db, rid, [1])
    assert [t['record_id'] for t in go(hour, db)] == rids


def test_error_on_one_record_does_not_stop_others(hour, db, monkeypatch, caplog):
    bad, good = record(db, finished=ago(minutes=3)), record(db, finished=ago(minutes=3))
    fill(db, bad, [1])
    fill(db, good, [1])
    maker = build(hour, db)
    real = maker.boundary

    def boundary(rid, rows):
        if rid == bad:
            raise OSError('диск')
        return real(rid, rows)
    monkeypatch.setattr(maker, 'boundary', boundary)
    maker.run_pass()
    assert [t['record_id'] for t in tasks(db)] == [good] and str(bad) in caplog.text
    assert [t['record_id'] for t in go(hour, db)] == [good, bad]      # следующий запуск попробует снова


def test_second_pass_is_not_started_while_first_runs(hour, db, monkeypatch):
    record(db, finished=ago(minutes=3))
    maker = build(hour, db)
    inner = []
    real = maker._process

    def process(rec):
        inner.append(maker.run_pass())
        return real(rec)
    monkeypatch.setattr(maker, '_process', process)
    assert maker.run_pass() is True and inner == [False]


# ------------------------------------------------------------------ пункт 10: папки без записи

def test_folders_without_record_are_removed(hour, db):
    rid = record(db)
    put_file(hour, rid, 'av', '1.ts')
    put_file(hour, 900, 'video', 'init_1.mp4')
    put_file(hour, 900, 'video', '5.m4s')
    stray = hour.segments_dir / 'заметки'
    stray.mkdir()
    go(hour, db)
    assert sorted(p.name for p in hour.segments_dir.iterdir()) == sorted([str(rid), 'заметки'])


@pytest.mark.parametrize('status', ['RECORDING', 'PAUSED', 'FINISHED'])
def test_folder_with_record_stays(hour, db, status):
    """Запись идёт, на паузе или ждёт скачивания — папка остаётся."""
    rid = record(db, status=status, finished=ago(hours=1) if status == 'FINISHED' else None)
    add_segment(db, rid, 1, downloaded=0)
    f = put_file(hour, rid, 'av', '1.ts')
    go(hour, db)
    assert f.exists()


def test_record_started_during_pass_keeps_its_folder(hour, db, monkeypatch):
    """Список папок читается раньше записей: папка новой записи под удаление не попадает."""
    sid, cid, _ = streamer_with_record(db)
    maker = build(hour, db)
    real = maker._folders

    def folders():
        found = real()
        rid = add_record(db, cid, sid)
        put_file(hour, rid, 'av', '1.ts')
        return found
    monkeypatch.setattr(maker, '_folders', folders)
    maker.run_pass()
    newest = db.one('SELECT MAX(id) AS id FROM record')['id']
    assert (hour.segments_dir / str(newest) / 'av' / '1.ts').exists()


def test_nothing_is_removed_when_records_cannot_be_read(hour, db, monkeypatch, caplog):
    put_file(hour, 900, 'av', '1.ts')
    maker = build(hour, db)
    real, reads = db.all, []

    def all_rows(sql, *args):
        if sql.startswith('SELECT id FROM record'):
            reads.append(sql)
            raise RuntimeError('база занята')
        return real(sql, *args)
    monkeypatch.setattr(db, 'all', all_rows)
    maker.run_pass()
    assert reads and (hour.segments_dir / '900').exists() and 'база занята' in caplog.text


def test_folder_that_cannot_be_removed_is_retried(hour, db, monkeypatch, caplog):
    """Папка не удалилась: записи уже нет, второго задания не будет, следующий проход удаляет папку."""
    rid = record(db, finished=ago(minutes=3))
    fill(db, rid, [1])
    put_file(hour, rid, 'av', '1.ts')
    put_file(hour, 901, 'av', '1.ts')
    maker = build(hour, db)
    real = maker._remove_folder

    def remove(path):
        if path.name == str(rid):
            raise PermissionError('занята')
        real(path)
    monkeypatch.setattr(maker, '_remove_folder', remove)
    maker.run_pass()
    assert (hour.segments_dir / str(rid)).exists() and not (hour.segments_dir / '901').exists()
    assert 'занята' in caplog.text
    assert [t['type'] for t in go(hour, db)] == ['last'] and not (hour.segments_dir / str(rid)).exists()


def test_no_segments_folder_yet(hour, db):
    assert go(hour, db) == []


def test_missing_segment_row_removed_by_home_frees_the_piece(hour, db):
    """Удалена последняя не скачанная строка куска — задание на этот кусок создаёт следующий проход."""
    rid = record(db)
    fill(db, rid, range(1, 8), created=OLD)
    db.run('UPDATE segment SET downloaded = 0 WHERE seq = 3')
    assert go(hour, db) == []
    db.run('DELETE FROM segment WHERE seq = 3')
    assert [seqs(t) for t in go(hour, db)] == [[1, 2, 4, 5, 6]]


def test_fixture_segment_default(db):
    rid = record(db)
    add_segment(db, rid, 1)
    assert segments(db, rid) == [1]
