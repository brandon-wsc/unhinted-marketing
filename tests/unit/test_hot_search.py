"""Hot search ingest unit tests — verifies blocking pytrends runs off the event loop."""

from __future__ import annotations

import threading

import pytest

from internal.perception import hot_search


@pytest.mark.asyncio
async def test_fetch_google_trends_hk_runs_in_worker_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    main_thread_id = threading.get_ident()
    observed_thread_ids: list[int] = []

    def fake_fetch() -> list[str]:
        observed_thread_ids.append(threading.get_ident())
        return ["香港美食", "週末好去處"]

    monkeypatch.setattr(hot_search, "_fetch_hk_titles", fake_fetch)

    items = await hot_search.fetch_google_trends_hk()

    assert len(items) == 2
    assert items[0]["title"] == "香港美食"
    assert items[0]["metrics"]["rank"] == 1
    assert observed_thread_ids
    assert observed_thread_ids[0] != main_thread_id
