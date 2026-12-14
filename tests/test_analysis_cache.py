import asyncio

from estimation_bot.analysis_cache import ValidatedScopeCache
from estimation_bot.models import ProjectScope, Task


def test_cache_reuses_only_validated_scope_and_returns_independent_copies():
    cache = ValidatedScopeCache()
    calls = 0

    async def analyzer(_text):
        nonlocal calls
        calls += 1
        return ProjectScope(tasks=[Task(name="Login", technologies=["React"])])

    async def exercise():
        first, first_hit = await cache.get_or_analyze("same workbook", analyzer)
        first.tasks[0].name = "mutated by workbook mapping"
        second, second_hit = await cache.get_or_analyze("same workbook", analyzer)
        _third, third_hit = await cache.get_or_analyze("changed workbook", analyzer)
        return first_hit, second_hit, second, third_hit

    first_hit, second_hit, second, third_hit = asyncio.run(exercise())

    assert first_hit is False
    assert second_hit is True
    assert second.tasks[0].name == "Login"
    assert third_hit is False
    assert calls == 2


def test_refresh_forces_new_analysis_and_replaces_cached_scope():
    cache = ValidatedScopeCache()
    calls = 0

    async def analyzer(_text):
        nonlocal calls
        calls += 1
        return ProjectScope(tasks=[Task(name=f"run {calls}")])

    async def exercise():
        await cache.get_or_analyze("same input", analyzer)
        refreshed, cache_hit = await cache.get_or_analyze("same input", analyzer, refresh=True)
        reused, reused_hit = await cache.get_or_analyze("same input", analyzer)
        return refreshed, cache_hit, reused, reused_hit

    refreshed, cache_hit, reused, reused_hit = asyncio.run(exercise())

    assert refreshed.tasks[0].name == "run 2"
    assert cache_hit is False
    assert reused.tasks[0].name == "run 2"
    assert reused_hit is True
    assert calls == 2


def test_concurrent_identical_analysis_is_single_flight():
    cache = ValidatedScopeCache()
    calls = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def analyzer(_text):
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return ProjectScope(tasks=[Task(name="Login")])

    async def exercise():
        first = asyncio.create_task(cache.get_or_analyze("same input", analyzer))
        await started.wait()
        second = asyncio.create_task(cache.get_or_analyze("same input", analyzer))
        await asyncio.sleep(0)
        release.set()
        return await asyncio.gather(first, second)

    results = asyncio.run(exercise())

    assert calls == 1
    assert results[0][1] is False
    assert results[1][1] is True


def test_cache_separates_authorization_namespaces():
    cache = ValidatedScopeCache()
    calls = 0

    async def analyzer(_text):
        nonlocal calls
        calls += 1
        return ProjectScope(tasks=[Task(name="Private scope")])

    async def exercise():
        await cache.get_or_analyze("same requirements", analyzer, namespace="chat:user-a")
        await cache.get_or_analyze("same requirements", analyzer, namespace="chat:user-b")
        await cache.get_or_analyze("same requirements", analyzer, namespace="chat:user-a")

    asyncio.run(exercise())
    assert calls == 2


def test_concurrent_refresh_requests_share_one_analysis():
    cache = ValidatedScopeCache()
    calls = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def analyzer(_text):
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return ProjectScope(tasks=[Task(name="Fresh scope")])

    async def exercise():
        first = asyncio.create_task(cache.get_or_analyze("input", analyzer, refresh=True))
        await started.wait()
        second = asyncio.create_task(cache.get_or_analyze("input", analyzer, refresh=True))
        await asyncio.sleep(0)
        release.set()
        return await asyncio.gather(first, second)

    values = asyncio.run(exercise())
    assert calls == 1
    assert [scope.tasks[0].name for scope, _ in values] == ["Fresh scope", "Fresh scope"]
