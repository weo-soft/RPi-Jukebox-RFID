import threading

import pytest

from components.jellyfin.endpoint_resolver import (
    PRIMARY_RETRY_SECONDS,
    JellyfinEndpointResolver,
    normalize_jellyfin_host,
)


PRIMARY = 'http://jellyfin.local:8096'
FALLBACK = 'https://jellyfin.example.org'


class FakeClock:
    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.mark.parametrize(('raw', 'expected'), [
    ('', ''),
    ('   ', ''),
    ('192.168.1.10:8096', 'http://192.168.1.10:8096'),
    (' http://jellyfin.local:8096/ ', 'http://jellyfin.local:8096'),
    ('http://host:8096/jellyfin/', 'http://host:8096/jellyfin'),
])
def test_normalize_host(raw, expected):
    assert normalize_jellyfin_host(raw) == expected


def test_single_address_is_the_only_candidate():
    resolver = JellyfinEndpointResolver(PRIMARY)

    assert resolver.addresses == (PRIMARY,)
    assert resolver.candidates() == (PRIMARY,)


def test_single_address_failure_keeps_it_as_the_next_candidate():
    clock = FakeClock()
    resolver = JellyfinEndpointResolver(PRIMARY, clock=clock)

    resolver.mark_unreachable(PRIMARY)

    assert resolver.candidates() == (PRIMARY,)


def test_primary_is_tried_before_the_fallback():
    resolver = JellyfinEndpointResolver(PRIMARY, FALLBACK)

    assert resolver.addresses == (PRIMARY, FALLBACK)
    assert resolver.candidates() == (PRIMARY, FALLBACK)


def test_failed_primary_moves_behind_the_fallback():
    clock = FakeClock()
    resolver = JellyfinEndpointResolver(PRIMARY, FALLBACK, clock=clock)

    resolver.mark_unreachable(PRIMARY)

    assert resolver.candidates() == (FALLBACK, PRIMARY)


def test_primary_returns_after_the_retry_interval():
    clock = FakeClock()
    resolver = JellyfinEndpointResolver(PRIMARY, FALLBACK, clock=clock)
    resolver.mark_unreachable(PRIMARY)

    clock.advance(PRIMARY_RETRY_SECONDS - 0.1)
    assert resolver.candidates() == (FALLBACK, PRIMARY)

    clock.advance(0.1)
    assert resolver.candidates() == (PRIMARY, FALLBACK)


def test_mark_reachable_clears_the_block_immediately():
    clock = FakeClock()
    resolver = JellyfinEndpointResolver(PRIMARY, FALLBACK, clock=clock)
    resolver.mark_unreachable(PRIMARY)

    resolver.mark_reachable(PRIMARY)

    assert resolver.candidates() == (PRIMARY, FALLBACK)


def test_successful_fallback_keeps_primary_blocked_until_expiry():
    clock = FakeClock()
    resolver = JellyfinEndpointResolver(PRIMARY, FALLBACK, clock=clock)
    resolver.mark_unreachable(PRIMARY)
    resolver.mark_reachable(FALLBACK)

    assert resolver.candidates() == (FALLBACK, PRIMARY)

    clock.advance(PRIMARY_RETRY_SECONDS)
    assert resolver.candidates() == (PRIMARY, FALLBACK)


def test_both_blocked_addresses_are_still_tried_primary_first():
    clock = FakeClock()
    resolver = JellyfinEndpointResolver(PRIMARY, FALLBACK, clock=clock)
    resolver.mark_unreachable(PRIMARY)
    resolver.mark_unreachable(FALLBACK)

    assert resolver.candidates() == (PRIMARY, FALLBACK)


def test_mark_unreachable_without_a_fallback_blocks_nothing():
    clock = FakeClock()
    resolver = JellyfinEndpointResolver(PRIMARY, clock=clock)

    resolver.mark_unreachable(PRIMARY)

    assert resolver.candidates() == (PRIMARY,)


def test_duplicate_addresses_are_used_once():
    resolver = JellyfinEndpointResolver(
        f'{PRIMARY}/', f' {PRIMARY} ')

    assert resolver.addresses == (PRIMARY,)
    assert resolver.candidates() == (PRIMARY,)


def test_missing_primary_keeps_the_fallback_usable():
    resolver = JellyfinEndpointResolver('', FALLBACK)

    assert resolver.addresses == (FALLBACK,)
    assert resolver.candidates() == (FALLBACK,)


def test_empty_addresses_produce_no_candidates():
    resolver = JellyfinEndpointResolver('', '   ')

    assert resolver.addresses == ()
    assert resolver.candidates() == ()


def test_unknown_address_mark_is_ignored():
    resolver = JellyfinEndpointResolver(PRIMARY, FALLBACK)

    resolver.mark_unreachable('http://other-host:8096')
    resolver.mark_reachable('http://other-host:8096')

    assert resolver.candidates() == (PRIMARY, FALLBACK)


def test_parallel_state_changes_stay_consistent():
    clock = FakeClock()
    resolver = JellyfinEndpointResolver(PRIMARY, FALLBACK, clock=clock)
    barrier = threading.Barrier(8)
    errors = []

    def work(index):
        try:
            barrier.wait(timeout=5)
            for step in range(200):
                if (index + step) % 2:
                    resolver.mark_unreachable(PRIMARY)
                    resolver.mark_unreachable(FALLBACK)
                else:
                    resolver.mark_reachable(PRIMARY)
                    resolver.mark_reachable(FALLBACK)
                assert len(resolver.candidates()) == 2
        except Exception as error:  # pragma: no cover - failure reporting
            errors.append(error)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert errors == []


def test_retry_interval_can_be_shortened_for_tests():
    clock = FakeClock()
    resolver = JellyfinEndpointResolver(
        PRIMARY, FALLBACK, retry_interval=0.0, clock=clock)

    resolver.mark_unreachable(PRIMARY)

    assert resolver.candidates() == (PRIMARY, FALLBACK)
