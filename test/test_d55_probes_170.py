"""Decision 55 probes for #170: sleepcheck behaviour the suite leaves unpinned."""

from __future__ import annotations

import asyncio
import datetime as dt
import inspect
from pathlib import Path

import pytest

from test.helpers import gates
from test.helpers.devtools import load

sleepcheck = load("sleepcheck")
Site = sleepcheck.Site
TODAY = dt.date(2026, 11, 24)


def _lines(source: str, in_src: bool = False) -> list[int]:
    return [site.line for site in sleepcheck.sites(source, in_src, TODAY)]


@pytest.mark.parametrize(
    "clock",
    [
        "time.monotonic",
        "time.monotonic_ns",
        "time.time",
        "time.time_ns",
        "time.perf_counter",
        "time.perf_counter_ns",
    ],
)
def test_every_clock_read_counts(clock: str) -> None:
    assert _lines(f"import time\nx = {clock}()\n") == [2]


@pytest.mark.parametrize("alias", ["time.sleep", "time.perf_counter", "asyncio.sleep"])
def test_assigned_alias_of_each_counted_call_counts(alias: str) -> None:
    arg = "0" if alias == "asyncio.sleep" else ""
    source = f"import asyncio\nimport time\nf = {alias}\nf({arg})\n"
    assert _lines(source) == [4]


def test_nested_loops_around_one_sleep_are_two_loops() -> None:
    source = (
        "import asyncio\n"
        "async def t():\n"
        "    for _ in range(2):\n"
        "        for _ in range(2):\n"
        "            await asyncio.sleep(0.01)\n"
        "    while x:\n"
        "        while y:\n"
        "            await asyncio.sleep(0.01)\n"
    )
    assert _lines(source) == [3, 4, 6, 7]


def test_loops_not_awaiting_sleep_are_not_counted() -> None:
    source = (
        "async def t(c):\n"
        "    for _ in range(3):\n"
        "        await c.run()\n"
        "    while not c.done:\n"
        "        await c.step()\n"
        "    for item in items:\n"
        "        pass\n"
    )
    assert _lines(source) == []


def test_async_for_over_range_awaiting_sleep_counts() -> None:
    source = (
        "import asyncio\nasync def t():\n    async for _ in range(3):\n"
        "        await asyncio.sleep(0.01)\n"
    )
    assert _lines(source) == [3]


def test_bool_delay_is_not_a_zero_yield() -> None:
    assert _lines("import asyncio\nasync def t():\n    await asyncio.sleep(False)\n") == []


@pytest.mark.parametrize(
    "expr",
    [
        "asyncio.get_event_loop().time()",
        "asyncio.get_running_loop().time()",
        "self._loop.time()",
        "self.EVENT_LOOP.time()",
        "loop.time()",
    ],
)
def test_loop_time_spellings_count(expr: str) -> None:
    assert _lines(f"import asyncio\nx = {expr}\n") == [2]


def test_time_on_other_objects_is_not_a_clock() -> None:
    assert _lines("x = fake.time()\ny = clock.time()\n") == []


def test_rejected_marker_below_the_ceiling_is_reported_with_the_count_line() -> None:
    marker = "# noqa: ELK204 -- live panel needs settle time (expires 2026-11-01, approved by Mitch Mitchell)"
    source = f"import time\ntime.sleep(1)  {marker}\n"
    found = {"test/a.py": sleepcheck.sites(source, False, TODAY)}
    out = sleepcheck.findings(found, {"test/a.py": 2})
    assert len(out) == 2
    assert out[0].startswith("test/a.py:2 ELK204 time.sleep()")
    assert "exception rejected: " in out[0]
    assert out[1] == "test/a.py:1 ELK204 count fell to 1; lower SLEEP_CEILING from 2"


def test_only_the_rejected_site_is_reported_at_the_ceiling() -> None:
    bad = "# noqa: ELK204 -- live panel needs settle time (expires 2026-11-01, approved by Mitch Mitchell)"
    source = f"import time\ntime.sleep(1)\ntime.sleep(2)  {bad}\n"
    found = {"test/a.py": sleepcheck.sites(source, False, TODAY)}
    out = sleepcheck.findings(found, {"test/a.py": 2})
    assert [line.split(" ")[0] for line in out] == ["test/a.py:3"]
    assert "exception rejected: " in out[0]


def test_two_rejected_sites_are_both_reported() -> None:
    bad = "# noqa: ELK204 -- live panel needs settle time (expires 2026-11-01, approved by Mitch Mitchell)"
    source = f"import time\ntime.sleep(1)  {bad}\ntime.sleep(2)  {bad}\n"
    found = {"test/a.py": sleepcheck.sites(source, False, TODAY)}
    out = sleepcheck.findings(found, {"test/a.py": 2})
    assert [line.split(" ")[0] for line in out] == ["test/a.py:2", "test/a.py:3"]


def test_unrejected_site_at_the_ceiling_has_no_rejection_text() -> None:
    found = {"test/a.py": sleepcheck.sites("import time\ntime.sleep(1)\n", False, TODAY)}
    assert "exception rejected" not in found["test/a.py"][0].text


def test_ceiling_entry_for_a_file_with_no_sites_fails() -> None:
    assert sleepcheck.findings({}, {"test/gone.py": 2}) == [
        "test/gone.py:1 ELK204 count fell to 0; lower SLEEP_CEILING from 2"
    ]


def test_unlisted_file_fails_above_zero() -> None:
    found = {"test/new.py": [Site(4, "time.sleep(); wait on a gate or drive the clock")]}
    assert sleepcheck.findings(found, {}) == [
        "test/new.py:4 ELK204 time.sleep(); wait on a gate or drive the clock (1 sites, ceiling 0)"
    ]


@pytest.fixture
def no_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sleepcheck, "SLEEP_CEILING", {})


def _tree(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def test_main_exits_one_on_an_unlisted_site_and_zero_on_a_clean_tree(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], no_ceiling: None
) -> None:
    dirty = _tree(tmp_path / "dirty", {"test/a.py": "import time\ntime.sleep(1)\n", "src/x.py": ""})
    clean = _tree(tmp_path / "clean", {"test/a.py": "x = 1\n", "src/x.py": ""})
    assert sleepcheck.main(["--root", str(dirty)], today=TODAY) == 1
    assert "test/a.py:2 ELK204" in capsys.readouterr().out
    assert sleepcheck.main(["--root", str(clean)], today=TODAY) == 0
    assert "sleepcheck: 0 finding(s)" in capsys.readouterr().out


def test_main_scans_src_recursively_and_flags_only_the_yield_seam(
    tmp_path: Path, no_ceiling: None
) -> None:
    seam = _tree(tmp_path / "seam", {"src/pkg/x.py": "import asyncio\nasyncio.sleep(0)\n"})
    clock = _tree(tmp_path / "clock", {"src/pkg/x.py": "import time\nt = time.monotonic()\n"})
    assert sleepcheck.main(["--root", str(seam)], today=TODAY) == 1
    assert sleepcheck.main(["--root", str(clock)], today=TODAY) == 0


def test_main_scans_test_subdirectories_but_not_fixtures(tmp_path: Path, no_ceiling: None) -> None:
    nested = _tree(tmp_path / "n", {"test/sub/deep/a.py": "import time\ntime.sleep(1)\n"})
    fixtures = _tree(tmp_path / "f", {"test/fixtures/a.py": "import time\ntime.sleep(1)\n"})
    assert sleepcheck.main(["--root", str(nested)], today=TODAY) == 1
    assert sleepcheck.main(["--root", str(fixtures)], today=TODAY) == 0


def test_main_counts_prints_the_ceiling_lines(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], no_ceiling: None
) -> None:
    root = _tree(tmp_path, {"test/a.py": "import time\ntime.sleep(1)\ntime.sleep(2)\n"})
    assert sleepcheck.main(["--root", str(root), "--counts"], today=TODAY) == 0
    assert capsys.readouterr().out == '    "test/a.py": 2,\n'


def test_main_baseline_replaces_the_frozen_ceiling(tmp_path: Path, no_ceiling: None) -> None:
    body = {"test/a.py": "import time\ntime.sleep(1)\n"}
    head = _tree(tmp_path / "head", body)
    same = _tree(tmp_path / "same", body)
    fewer = _tree(tmp_path / "fewer", {"test/a.py": "x = 1\n"})
    assert sleepcheck.main(["--root", str(head)], today=TODAY) == 1
    assert sleepcheck.main(["--root", str(head), "--baseline", str(same)], today=TODAY) == 0
    assert sleepcheck.main(["--root", str(head), "--baseline", str(fewer)], today=TODAY) == 1


def test_main_honours_a_marker_valid_today_and_rejects_an_expired_one(
    tmp_path: Path, no_ceiling: None
) -> None:
    mark = (
        "# noqa: ELK204 -- live panel needs settle time (expires {d}, approved by Mitch Mitchell)"
    )
    ok = mark.format(d=(TODAY + dt.timedelta(days=1)).isoformat())
    old = mark.format(d=(TODAY - dt.timedelta(days=1)).isoformat())
    good = _tree(tmp_path / "good", {"test/a.py": f"import time\ntime.sleep(1)  {ok}\n"})
    bad = _tree(tmp_path / "bad", {"test/a.py": f"import time\ntime.sleep(1)  {old}\n"})
    assert sleepcheck.main(["--root", str(good)], today=TODAY) == 0
    assert sleepcheck.main(["--root", str(bad), "--baseline", str(good)], today=TODAY) == 1


def test_lint_runs_sleepcheck(monkeypatch: pytest.MonkeyPatch) -> None:
    lint = load("lint")
    calls: list[list[str]] = []
    monkeypatch.setattr(lint, "run", lambda cmd: calls.append(cmd) or 0)
    assert lint.main() == 0
    assert ["python", "devtools/sleepcheck.py"] in calls


def test_pytest_timeout_is_configured(request: pytest.FixtureRequest) -> None:
    assert request.config.getini("timeout") == "120"


async def test_checkpoint_wait_reached_honours_its_bound() -> None:
    checkpoint = gates.Checkpoint("send")
    with pytest.raises(AssertionError, match="checkpoint 'send' did not happen within 0.01s"):
        await checkpoint.wait_reached(timeout_s=0.01)


def test_default_gate_bound_is_short() -> None:
    assert gates.DEFAULT_TIMEOUT_S <= 10
    assert (
        inspect.signature(gates.wait_event).parameters["timeout_s"].default
        == gates.DEFAULT_TIMEOUT_S
    )


async def test_wait_future_message_names_the_step() -> None:
    future: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    with pytest.raises(AssertionError, match="ack did not resolve within 0.01s"):
        await gates.wait_future(future, "ack", timeout_s=0.01)


def test_rejection_is_carried_as_data_not_found_in_the_text() -> None:
    marker = "# noqa: ELK204 -- live panel needs settle time (expires 2026-11-01, approved by Mitch Mitchell)"
    source = f"import time\ntime.sleep(1)  {marker}\ntime.sleep(2)\n"
    rejected, plain = sleepcheck.sites(source, False, TODAY)
    assert rejected.rejection == "exception expired on 2026-11-01"
    assert plain.rejection is None
    assert "exception rejected" not in rejected.text


def test_site_text_that_looks_like_a_rejection_is_not_reported_at_the_ceiling() -> None:
    text = "time.sleep()" + sleepcheck.REJECTED + "x)"
    found = {"test/a.py": [Site(2, text)]}
    assert sleepcheck.findings(found, {"test/a.py": 1}) == []


def test_main_takes_the_date_it_is_given(tmp_path: Path, no_ceiling: None) -> None:
    marker = "# noqa: ELK204 -- live panel needs settle time (expires 2026-12-01, approved by Mitch Mitchell)"
    tree = _tree(tmp_path / "t", {"test/a.py": f"import time\ntime.sleep(1)  {marker}\n"})
    baseline = _tree(tmp_path / "b", {"test/a.py": "x = 1\n"})
    assert sleepcheck.main(["--root", str(tree)], today=dt.date(2026, 11, 30)) == 0
    assert (
        sleepcheck.main(
            ["--root", str(tree), "--baseline", str(baseline)], today=dt.date(2026, 12, 2)
        )
        == 1
    )


def test_findings_include_the_rejection_reason() -> None:
    marker = "# noqa: ELK204 -- live panel needs settle time (expires 2026-11-01, approved by Mitch Mitchell)"
    source = f"import time\ntime.sleep(1)  {marker}\n"
    found = {"test/a.py": sleepcheck.sites(source, False, TODAY)}
    reason = found["test/a.py"][0].rejection
    assert reason == "exception expired on 2026-11-01"
    out = sleepcheck.findings(found, {"test/a.py": 1})
    assert reason in out[0]
