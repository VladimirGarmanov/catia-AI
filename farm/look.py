"""Terminal screens in the Claude Code style: dark, coral accent, rounded panels.

Pure functions from data to Rich renderables, so they can be checked without Windows.
"""

import time

from rich import box
from rich.console import Group
from rich.panel import Panel
from rich.progress_bar import ProgressBar
from rich.table import Table
from rich.text import Text

CORAL = "#D97757"
SAND = "#E8D5C4"
DIM = "#8C8C8C"
OK = "#7FB685"
BAD = "#E06C6C"
WARN = "#E5C07B"

STATES = {
    "starting": "запуск",
    "starting CATIA": "запуск CATIA",
    "idle": "ждёт",
    "no work right now": "нет работы",
    "waiting for a free slot": "ждёт свободного места",
    "asking for a pack": "просит пакет",
    "downloading pack": "качает пакет",
    "building": "строит",
    "uploading results": "отправляет результаты",
    "error, retrying": "ошибка, повтор",
}
EVENTS = {
    "done": "✓ готово",
    "started": "начал",
    "failed": "✗ ошибка",
    "returned_unstarted": "↩ вернул в очередь",
    "lease_expired": "⌛ аренда истекла",
}
SPIN = "✻✺✹✸✷✶✵✴"


def say(state):
    state = state or "—"
    if state.startswith("boss unreachable"):
        return "начальник недоступен, жду"
    if state.startswith("CATIA dialog"):
        return "окно CATIA: " + state.split(":", 1)[-1].strip()
    return STATES.get(state, state)


def spinner():
    return SPIN[int(time.time() * 6) % len(SPIN)]


def ago(seconds):
    seconds = int(max(0, seconds))
    if seconds < 90:
        return f"{seconds} с"
    if seconds < 5400:
        return f"{seconds // 60} мин"
    return f"{seconds // 3600} ч {seconds % 3600 // 60} мин"


def bar(done, total, width=24):
    return ProgressBar(
        total=max(total, 1), completed=done, width=width,
        complete_style=CORAL, finished_style=OK, style="#3A3A3A",
    )


def frame(body, title, subtitle=None):
    return Panel(
        body,
        title=Text.assemble(("✻ ", CORAL), (title, f"bold {SAND}")),
        title_align="left",
        subtitle=Text(subtitle, style=DIM) if subtitle else None,
        subtitle_align="right",
        border_style=CORAL,
        box=box.ROUNDED,
        padding=(0, 1),
    )


def busy(state):
    return state in ("building", "downloading pack", "uploading results", "starting CATIA")


# --- the window on a school computer -------------------------------------------------------


def worker_screen(agent):
    head = Table.grid(padding=(0, 1))
    head.add_column(style=CORAL)
    head.add_column()
    if agent.boss and agent.hello:
        head.add_row("⏺", Text.assemble(("начальник  ", DIM), (agent.boss, SAND), ("  ● на связи", OK)))
    else:
        head.add_row("⏺", Text.assemble(("начальник  ", DIM), ("ищу в сети…", WARN)))
    head.add_row("⏺", Text.assemble(("версия     ", DIM), (agent.version[:8], SAND)))
    if agent.problem:
        head.add_row("⏺", Text(agent.problem, style=WARN))
    parts = [frame(head, "CATIA FARM", agent.name)]
    log = []
    states = agent.lane_states()
    for s in states:
        log += s.get("log", [])
        grid = Table.grid(padding=(0, 1))
        grid.add_column(width=2)
        grid.add_column()
        icon = Text(spinner() if busy(s.get("state")) else "⏺", style=CORAL)
        grid.add_row(icon, Text.assemble((say(s.get("state")), f"bold {SAND}"),
                                         ("  " + (s.get("current") or ""), DIM)))
        if s.get("pack_size"):
            row = Table.grid(padding=(0, 1))
            row.add_row(Text("пакет", style=DIM), bar(s.get("pack_index", 0), s["pack_size"]),
                        Text(f"{s.get('pack_index', 0)}/{s['pack_size']}", style=SAND),
                        Text(f"✓ {s.get('pack_done', 0)}", style=OK),
                        Text(f"✗ {s.get('pack_failed', 0)}", style=BAD))
            grid.add_row("", row)
        grid.add_row("", Text.assemble(
            ("всего  ", DIM), (f"✓ {s.get('done', 0)}", OK), ("  ", ""),
            (f"✗ {s.get('failed', 0)}", BAD),
            ("   работает " + ago(time.time() - s.get("started", time.time())), DIM)))
        if s.get("last_error"):
            grid.add_row("", Text("последняя ошибка: " + s["last_error"], style=BAD))
        parts.append(frame(grid, "CATIA" if len(states) == 1 else f"CATIA #{s.get('lane', 0) + 1}"))
    lines = Text()
    for ts, text in sorted(log)[-12:]:
        style = OK if text.startswith("✓") else BAD if text.startswith("✗") else SAND
        lines.append("> ", style=CORAL)
        lines.append(time.strftime("%H:%M:%S ", time.localtime(ts)), style=DIM)
        lines.append(text + "\n", style=style)
    parts.append(frame(lines or Text("пока пусто", style=DIM), "журнал"))
    parts.append(Text("  не закрывайте это окно · Ctrl+C — остановить", style=DIM))
    return Group(*parts)


# --- the boss panel on the MacBook -----------------------------------------------------------


def number(n):
    return f"{int(n):,}".replace(",", " ")


def boss_screen(s):
    counts = s["counts"]
    total = sum(counts.values())
    done = counts.get("done", 0)
    left = counts.get("pending", 0) + counts.get("leased", 0)
    rate = s["rate_per_hour"]
    eta = ago(left / rate * 3600) if rate else "—"
    state = Text("⏸ пауза", style=WARN) if s["paused"] else Text("▶ работает", style=OK)
    summary = Table.grid(padding=(0, 2))
    summary.add_row(
        Text.assemble(("готово  ", DIM), (number(done), f"bold {SAND}"), (f" / {number(total)}", DIM)),
        bar(done, total, 40),
        Text(f"{100 * done / total:.1f}%" if total else "—", style=CORAL),
    )
    summary.add_row(
        Text.assemble(("в работе ", DIM), (number(counts.get("leased", 0)), SAND),
                      ("  очередь ", DIM), (number(counts.get("pending", 0)), SAND)),
        Text.assemble(("ошибки ", DIM), (number(counts.get("failed", 0)), BAD),
                      ("  пропущено ", DIM), (number(counts.get("skipped", 0)), DIM)),
        "",
    )
    disk = s["free_gb"]
    summary.add_row(
        Text.assemble(("скорость ", DIM), (f"{rate:.0f} дет/ч", SAND), ("  осталось ~", DIM), (eta, SAND)),
        Text.assemble(("диск свободно ", DIM),
                      (f"{disk:.0f} ГБ", BAD if disk < s["min_free_gb"] else SAND)),
        state,
    )
    subtitle = f"{s['address']} · версия {s['version'][:8]}"
    parts = [frame(summary, "CATIA FARM · начальник", subtitle)]
    if s.get("warning"):
        parts.append(Text("  ⚠ " + s["warning"], style=WARN))

    machines = Table(box=None, padding=(0, 1), expand=True, show_edge=False,
                     header_style=DIM)
    for col, kw in (("", {"width": 1}), ("машина", {}), ("что делает", {}), ("деталь", {"ratio": 1}),
                    ("пакет", {}), ("✓", {"justify": "right"}), ("✗", {"justify": "right"}),
                    ("за час", {"justify": "right"}), ("CPU", {"justify": "right"}),
                    ("RAM", {"justify": "right"}), ("версия", {})):
        machines.add_column(col, **kw)
    online = 0
    for w in s["workers"]:
        t = w["telemetry"] or {}
        live = w["age"] is not None and w["age"] < 90
        online += live
        if not live:
            seen = ago(w["age"]) + " назад" if w["age"] is not None else "никогда"
            machines.add_row(Text("○", style=DIM), Text(w["name"], style=DIM),
                             Text(f"нет связи · {seen}", style=DIM), *[""] * 8)
            continue
        state = t.get("state")
        dot = Text("⏸" if w["paused"] else "●", style=WARN if w["paused"] else OK)
        pack = ""
        if t.get("pack_size"):
            pack = Text(f"{t.get('pack_index', 0)}/{t['pack_size']}", style=SAND)
        machines.add_row(
            dot,
            Text(w["name"], style=f"bold {SAND}"),
            Text((spinner() + " " if busy(state) else "") + say(state),
                 style=CORAL if busy(state) else SAND),
            Text(t.get("current") or "", style=DIM, overflow="ellipsis", no_wrap=True),
            pack,
            Text(number(w["done_total"]), style=OK),
            Text(number(w["failed_total"]), style=BAD if w["failed_total"] else DIM),
            Text(number(w["rate"]), style=SAND),
            Text(f"{t.get('cpu', 0):.0f}%", style=DIM),
            Text(f"{t.get('memory_percent', 0):.0f}%", style=DIM),
            Text(str(t.get("version", ""))[:8],
                 style=DIM if str(t.get("version", "")) == s["version"] else WARN),
        )
    parts.append(frame(machines, f"машины · {online}/{len(s['workers'])} на связи"))

    bottom = Table.grid(expand=True, padding=(0, 1))
    bottom.add_column(ratio=1)
    bottom.add_column(ratio=2)
    reasons = Text()
    for r in s["reasons"][:8]:
        reasons.append(f"{number(r['n']):>6} ", style=BAD)
        reasons.append(r["reason"] + "\n", style=SAND)
    events = Text()
    for e in s["events"][:10]:
        good = e["code"] in ("done", "started")
        events.append("> ", style=CORAL)
        events.append(e["ts"].strftime("%H:%M:%S "), style=DIM)
        events.append(f"{e['worker'] or '—'} ", style=SAND)
        quiet = e["code"] in ("returned_unstarted", "lease_expired")
        events.append(EVENTS.get(e["code"], "✗ " + e["code"]),
                      style=OK if good else DIM if quiet else BAD)
        events.append(f"  {e['item'] or ''}\n", style=DIM)
    bottom.add_row(frame(reasons or Text("ошибок нет", style=DIM), "причины ошибок"),
                   frame(events or Text("пока тихо", style=DIM), "события"))
    parts.append(bottom)
    keys = Text("  ")
    for key, label in (("p", "пауза/продолжить"), ("r", "повторить ошибки"), ("q", "выход")):
        keys.append(f"[{key}]", style=f"bold {CORAL}")
        keys.append(f" {label}   ", style=DIM)
    parts.append(keys)
    return Group(*parts)
