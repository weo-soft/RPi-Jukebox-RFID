import queue
import time
from unittest.mock import Mock

from components.player.history import PlaybackHistory


class FakeClock:
    def __init__(self, value=1_000_000.0):
        self.value = value

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


def make_history(tmp_path, clock=None, **kwargs):
    clock = clock or FakeClock()
    history = PlaybackHistory(
        tmp_path / 'history.sqlite',
        clock=clock,
        wall_clock=clock,
        **kwargs,
    )
    return history, clock


def status(state='play', *, key='service:jellyfin:track:1',
           elapsed='0', duration='120', title='Title', artist='Artist',
           album='Album', provider='jellyfin'):
    value = {
        'state': state,
        'songid': key,
        'file': key,
        'elapsed': elapsed,
        'title': title,
        'artist': artist,
        'album': album,
        'provider': provider,
    }
    if duration is not None:
        value['duration'] = duration
    return value


def test_repeated_status_of_one_play_is_recorded_once(tmp_path):
    history, _clock = make_history(tmp_path)
    for _ in range(5):
        history.handle_status(status())

    recent = history.get_recent()
    assert len(recent) == 1
    assert recent[0]['media_key'] == 'service:jellyfin:track:1'
    assert recent[0]['title'] == 'Title'
    assert recent[0]['ended_at'] is None
    assert history.get_last()['play_count'] == 1
    assert history.get_stats()['plays'] == 1


def test_progress_is_written_at_the_configured_interval(tmp_path):
    history, clock = make_history(tmp_path, progress_interval=15)
    history.handle_status(status(elapsed='5'))
    assert history.get_last()['resume_position'] == 5

    clock.advance(10)
    history.handle_status(status(elapsed='20'))
    assert history.get_last()['resume_position'] == 5

    clock.advance(6)
    history.handle_status(status(elapsed='26'))
    assert history.get_last()['resume_position'] == 26
    assert history.get_recent()[0]['position'] == 26


def test_pause_and_stop_keep_the_resume_position(tmp_path):
    history, clock = make_history(tmp_path)
    history.handle_status(status(elapsed='5'))
    clock.advance(15)
    history.handle_status(status('pause', elapsed='30'))
    assert history.get_last()['resume_position'] == 30

    history.handle_status(status('stop'))
    play = history.get_recent()[0]
    assert play['ended_at'] is not None
    assert play['completed'] is False
    assert play['position'] == 30
    assert history.get_last()['resume_position'] == 30

    clock.advance(1)
    history.handle_status(status(elapsed='0'))
    assert len(history.get_recent()) == 2
    assert history.get_last()['play_count'] == 2
    assert history.get_last()['resume_position'] == 0


def test_completed_track_resets_the_resume_position(tmp_path):
    history, clock = make_history(tmp_path)
    history.handle_status(status(elapsed='0', duration='100'))
    clock.advance(10)
    history.handle_status(status(elapsed='99.5', duration='100'))
    history.handle_status(status('stop'))

    play = history.get_recent()[0]
    assert play['completed'] is True
    assert history.get_last()['resume_position'] == 0


def test_metadata_is_updated_when_it_arrives_later(tmp_path):
    history, clock = make_history(tmp_path)
    history.handle_status(status(title='', artist='', album=''))
    clock.advance(20)
    history.handle_status(status(title='Resolved', artist='Artist', album='Album'))

    assert history.get_recent()[0]['title'] == 'Resolved'
    assert history.get_last()['title'] == 'Resolved'


def test_most_played_orders_by_play_count(tmp_path):
    history, clock = make_history(tmp_path)
    for index, key in enumerate((
            'file-a', 'file-b', 'file-a')):
        clock.advance(1)
        history.handle_status(status(key=key, provider='mpd'))
        history.handle_status(status('stop', key=key, provider='mpd'))

    most_played = history.get_most_played()
    assert [item['media_key'] for item in most_played] == ['file-a', 'file-b']
    assert most_played[0]['play_count'] == 2
    assert most_played[1]['play_count'] == 1


def test_retention_prunes_old_plays_and_media(tmp_path):
    history, clock = make_history(tmp_path, retention_days=1)
    history.handle_status(status(key='old', duration=None))
    history.handle_status(status('stop', key='old'))
    clock.advance(2 * 86400)
    history.handle_status(status(key='new', duration=None))

    recent = history.get_recent()
    assert [item['media_key'] for item in recent] == ['new']
    assert [item['media_key'] for item in history.get_most_played()] == ['new']


def test_max_entries_limits_the_play_sessions(tmp_path):
    history, clock = make_history(tmp_path, max_entries=3, retention_days=0)
    for index in range(5):
        clock.advance(1)
        history.handle_status(status(key=f'file-{index}', provider='mpd'))
        history.handle_status(status('stop', key=f'file-{index}', provider='mpd'))

    recent = history.get_recent()
    assert len(recent) == 3
    assert [item['media_key'] for item in recent] == [
        'file-4', 'file-3', 'file-2']


def test_query_limits_are_bounded(tmp_path):
    history, _clock = make_history(tmp_path)
    history.handle_status(status())

    assert len(history.get_recent(100000)) == 1
    assert len(history.get_recent('invalid')) == 1


class FakeSubscriber:
    def __init__(self):
        self.queue = queue.Queue()
        self.closed = False

    def receive(self, timeout=None):
        return self.queue.get(timeout=timeout)

    def close(self):
        self.closed = True


def test_subscriber_records_status_until_stopped(tmp_path):
    subscriber = FakeSubscriber()
    history, _clock = make_history(
        tmp_path, subscriber_factory=lambda topics: subscriber)
    history.start()
    try:
        subscriber.queue.put(('playerstatus', status()))
        deadline = time.monotonic() + 2.0
        while (history.get_stats()['plays'] == 0
               and time.monotonic() < deadline):
            time.sleep(0.01)
        assert history.get_stats()['plays'] == 1
    finally:
        history.stop()
    assert subscriber.closed is True


def test_start_registers_the_history_service(tmp_path, monkeypatch):
    from components.player import history as history_module

    created = PlaybackHistory(tmp_path / 'history.sqlite')
    registered = {}
    monkeypatch.setattr(history_module, '_history', None)
    monkeypatch.setattr(
        history_module, 'create_playback_history', lambda: created)
    monkeypatch.setattr(
        history_module.plugs, 'loaded_as', lambda name: 'player')
    monkeypatch.setattr(
        history_module.plugs, 'register',
        lambda obj, **kwargs: registered.update(obj=obj, **kwargs))
    start = Mock()
    stop = Mock()
    monkeypatch.setattr(created, 'start', start)
    monkeypatch.setattr(created, 'stop', stop)

    result = history_module.start_playback_history('components.player')
    assert result is created
    assert registered['obj'] is created
    assert registered['name'] == 'history'
    assert registered['package'] == 'player'
    start.assert_called_once_with()

    history_module.stop_playback_history()
    stop.assert_called_once_with()


def test_open_play_is_closed_when_the_store_restarts(tmp_path):
    history, clock = make_history(tmp_path)
    history.handle_status(status())

    reopened = PlaybackHistory(
        tmp_path / 'history.sqlite',
        clock=clock,
        wall_clock=clock,
    )
    play = reopened.get_recent()[0]
    assert play['ended_at'] is not None
