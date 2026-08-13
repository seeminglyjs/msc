#!/usr/bin/env python3
"""msc — 맥 자원 사용량 터미널 모니터 (mac system check).

표준 라이브러리만 사용한다. 외부 패키지 설치 불필요.
CPU 사용률은 프로세스별 누적 CPU 시간의 차분으로 직접 계산한다.
(macOS 의 `ps %cpu` 는 프로세스 생애 평균이라 순간 사용률로는 못 쓴다.)
"""

import argparse
import os
import re
import select
import signal
import subprocess
import sys
import termios
import time
import tty
import unicodedata

# ── ANSI 제어 문자 ──────────────────────────────────────────────
ESC = "\x1b"
ALT_SCREEN_ON = f"{ESC}[?1049h"
ALT_SCREEN_OFF = f"{ESC}[?1049l"
CURSOR_HIDE = f"{ESC}[?25l"
CURSOR_SHOW = f"{ESC}[?25h"
CURSOR_HOME = f"{ESC}[H"
CLEAR_LINE = f"{ESC}[K"
CLEAR_BELOW = f"{ESC}[J"

RESET = f"{ESC}[0m"
BOLD = f"{ESC}[1m"
DIM = f"{ESC}[2m"
GREEN = f"{ESC}[38;5;40m"
YELLOW = f"{ESC}[38;5;220m"
RED = f"{ESC}[38;5;203m"
BLUE = f"{ESC}[38;5;75m"
CYAN = f"{ESC}[38;5;80m"
GRAY = f"{ESC}[38;5;244m"
HEADER_BG = f"{ESC}[48;5;238m{ESC}[38;5;255m"

BLOCKS = "▏▎▍▌▋▊▉█"


# ── 문자열 폭 계산 (한글·CJK 는 두 칸 차지) ────────────────────
def dwidth(s: str) -> int:
    total = 0
    for ch in s:
        if unicodedata.combining(ch):
            continue
        total += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return total


def dtrunc(s: str, width: int) -> str:
    """표시 폭 기준으로 자른다. 잘린 경우 끝에 … 를 붙인다."""
    if dwidth(s) <= width:
        return s
    out, used = [], 0
    for ch in s:
        w = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if used + w > width - 1:
            break
        out.append(ch)
        used += w
    return "".join(out) + "…"


def dpad(s: str, width: int) -> str:
    """표시 폭 기준 왼쪽 정렬 패딩."""
    s = dtrunc(s, width)
    return s + " " * max(0, width - dwidth(s))


def rpad(s: str, width: int) -> str:
    """표시 폭 기준 오른쪽 정렬 패딩."""
    s = dtrunc(s, width)
    return " " * max(0, width - dwidth(s)) + s


# ── 시스템 정보 수집 ────────────────────────────────────────────
def sysctl_many(*names: str) -> list:
    """여러 값을 sysctl 한 번으로 읽는다. 프로세스 생성 횟수를 줄이려는 것."""
    try:
        out = subprocess.run(
            ["sysctl", "-n", *names], capture_output=True, text=True, timeout=2
        ).stdout.splitlines()
    except Exception:
        out = []
    out += [""] * (len(names) - len(out))
    return [line.strip() for line in out[: len(names)]]


def sysctl(name: str) -> str:
    return sysctl_many(name)[0]


def sysctl_int(name: str, default: int = 0) -> int:
    try:
        return int(sysctl(name))
    except ValueError:
        return default


NCPU = sysctl_int("hw.logicalcpu", os.cpu_count() or 1)
MEM_TOTAL = sysctl_int("hw.memsize", 0)
CPU_BRAND = sysctl("machdep.cpu.brand_string") or "Apple Silicon"


def parse_cputime(raw: str) -> float:
    """ps 의 TIME 컬럼(`12:34.56`, `1:02:03`)을 초 단위로 바꾼다."""
    parts = raw.split(":")
    seconds = 0.0
    try:
        for part in parts:
            seconds = seconds * 60 + float(part)
    except ValueError:
        return 0.0
    return seconds


def proc_name(args: str) -> str:
    """전체 명령줄에서 사람이 읽을 이름만 뽑는다.

    실행 파일 경로에 공백이 들어가는 경우(`/Applications/Google Chrome.app/...`)가
    있어서 첫 공백이 아니라 첫 옵션 플래그(` -`) 앞까지를 경로로 본다.
    """
    exe = args.split(" -")[0].strip()
    name = os.path.basename(exe) or exe
    return name or args[:40]


def sample_processes() -> dict:
    """{pid: (cpu_seconds, rss_bytes, name)} 스냅샷."""
    try:
        out = subprocess.run(
            ["ps", "-Ao", "pid=,rss=,time=,args="],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout
    except Exception:
        return {}

    procs = {}
    for line in out.splitlines():
        fields = line.split(None, 3)
        if len(fields) < 4:
            continue
        pid_s, rss_s, time_s, args = fields
        try:
            pid = int(pid_s)
            rss = int(rss_s) * 1024  # ps 의 rss 단위는 KB
        except ValueError:
            continue
        procs[pid] = (parse_cputime(time_s), rss, proc_name(args))
    return procs


VM_STAT_RE = re.compile(r'^"?([A-Za-z][^":]*)"?:\s+(\d+)')


def read_memory() -> dict:
    """vm_stat 을 읽어 활성 상태 보기(Activity Monitor)와 비슷한 값으로 환산한다."""
    info = {
        "used": 0,
        "compressed": 0,
        "wired": 0,
        "app": 0,
        "cached": 0,
        "total": MEM_TOTAL,
    }
    try:
        out = subprocess.run(
            ["vm_stat"], capture_output=True, text=True, timeout=3
        ).stdout
    except Exception:
        return info

    page_size = 4096
    head = re.search(r"page size of (\d+) bytes", out)
    if head:
        page_size = int(head.group(1))

    pages = {}
    for line in out.splitlines()[1:]:
        m = VM_STAT_RE.match(line.strip())
        if m:
            pages[m.group(1).strip().lower()] = int(m.group(2))

    def pg(key: str) -> int:
        return pages.get(key, 0) * page_size

    wired = pg("pages wired down")
    compressed = pg("pages occupied by compressor")
    anonymous = pg("anonymous pages")
    purgeable = pg("pages purgeable")
    cached = pg("file-backed pages")

    app = max(0, anonymous - purgeable)
    used = min(MEM_TOTAL, app + wired + compressed)

    info.update(
        {
            "used": used,
            "compressed": compressed,
            "wired": wired,
            "app": app,
            "cached": cached,
        }
    )
    return info


SWAP_RE = re.compile(r"total = ([\d.]+)([MGK])\s+used = ([\d.]+)([MGK])")
UNIT_MULT = {"K": 1024, "M": 1024**2, "G": 1024**3}
PRESSURE_LABEL = {1: ("여유", GREEN), 2: ("주의", YELLOW), 4: ("위험", RED)}


def read_swap_and_pressure() -> tuple:
    """(스왑 사용 바이트, 스왑 전체 바이트, 압박 표시글, 압박 색)."""
    swap_raw, level_raw = sysctl_many(
        "vm.swapusage", "kern.memorystatus_vm_pressure_level"
    )
    m = SWAP_RE.search(swap_raw)
    if m:
        total = int(float(m.group(1)) * UNIT_MULT[m.group(2)])
        used = int(float(m.group(3)) * UNIT_MULT[m.group(4)])
    else:
        used = total = 0
    try:
        level = int(level_raw)
    except ValueError:
        level = 1
    text, color = PRESSURE_LABEL.get(level, ("알 수 없음", GRAY))
    return (used, total, text, color)


# ── 표시 도우미 ─────────────────────────────────────────────────
def human_bytes(n: float) -> str:
    if n >= 1024**3:
        return f"{n / 1024**3:.1f}GB"
    if n >= 1024**2:
        return f"{n / 1024**2:.0f}MB"
    if n >= 1024:
        return f"{n / 1024:.0f}KB"
    return f"{int(n)}B"


def level_color(frac: float) -> str:
    if frac >= 0.85:
        return RED
    if frac >= 0.60:
        return YELLOW
    return GREEN


def draw_bar(frac: float, width: int, color: str = "") -> str:
    frac = max(0.0, min(1.0, frac))
    color = color or level_color(frac)
    filled = frac * width
    full = int(filled)
    body = "█" * full
    if full < width:
        eighths = int((filled - full) * 8)
        if eighths > 0:
            body += BLOCKS[eighths - 1]
    empty = width - len(body)
    return f"{color}{body}{RESET}{DIM}{'·' * empty}{RESET}"


# ── 화면 구성 ───────────────────────────────────────────────────
class Monitor:
    def __init__(self, interval: float, sort_key: str):
        self.interval = interval
        self.sort_key = sort_key  # "cpu" 또는 "mem"
        self.prev = {}
        self.prev_t = 0.0
        self.rows = []
        self.total_cpu = 0.0
        self.ready = False
        # 외부 명령 결과는 여기 담아둔다. 키를 눌러 다시 그릴 때 명령을 또 돌리지 않으려는 것
        self.mem = {"used": 0, "compressed": 0, "wired": 0, "app": 0, "cached": 0,
                    "total": MEM_TOTAL}
        self.swap = (0, 0, "여유", GREEN)
        self.load = (0.0, 0.0, 0.0)

    def tick(self):
        now = time.monotonic()
        procs = sample_processes()
        self.mem = read_memory()
        self.swap = read_swap_and_pressure()
        try:
            self.load = os.getloadavg()
        except OSError:
            self.load = (0.0, 0.0, 0.0)

        rows = []
        busy = 0.0
        elapsed = now - self.prev_t if self.prev_t else 0.0

        for pid, (cpu_s, rss, name) in procs.items():
            pct = 0.0
            if elapsed > 0 and pid in self.prev:
                delta = cpu_s - self.prev[pid][0]
                if delta > 0:
                    pct = delta / elapsed * 100.0
                    busy += delta
            rows.append((pid, pct, rss, name))

        if elapsed > 0:
            self.total_cpu = min(100.0, busy / (elapsed * NCPU) * 100.0)
            self.ready = True

        self.rows = rows
        self.prev = procs
        self.prev_t = now

    def sorted_rows(self, limit: int):
        idx = 1 if self.sort_key == "cpu" else 2
        rows = sorted(self.rows, key=lambda r: r[idx], reverse=True)
        return rows[:limit]

    def render(self, cols: int, lines: int) -> str:
        cols = max(52, cols)
        mem = self.mem
        swap_used, swap_total, pressure_text, pressure_color = self.swap
        load = self.load

        bar_w = max(12, min(28, cols - 44))
        label_w = 7
        out = []

        # 제목 줄
        title = f" msc  {DIM}{dtrunc(CPU_BRAND, cols - 34)}{RESET}{HEADER_BG}"
        clock = time.strftime("%H:%M:%S")
        right = f"{clock}  {self.interval:.1f}초 주기 "
        pad = max(1, cols - dwidth(f" msc  {dtrunc(CPU_BRAND, cols - 34)}") - dwidth(right))
        out.append(f"{HEADER_BG}{BOLD}{title}{' ' * pad}{right}{RESET}")
        out.append("")

        # CPU
        cpu_frac = self.total_cpu / 100.0
        cpu_val = f"{self.total_cpu:5.1f}%" if self.ready else "  측정 중"
        out.append(
            f" {dpad('CPU', label_w)}{draw_bar(cpu_frac, bar_w)}  "
            f"{BOLD}{cpu_val}{RESET}  {GRAY}{NCPU}코어  "
            f"부하 {load[0]:.2f} {load[1]:.2f} {load[2]:.2f}{RESET}"
        )

        # 메모리
        mem_frac = mem["used"] / mem["total"] if mem["total"] else 0.0
        out.append(
            f" {dpad('메모리', label_w)}{draw_bar(mem_frac, bar_w)}  "
            f"{BOLD}{human_bytes(mem['used'])} / {human_bytes(mem['total'])}{RESET}  "
            f"{GRAY}앱 {human_bytes(mem['app'])}  "
            f"고정 {human_bytes(mem['wired'])}  "
            f"압축 {human_bytes(mem['compressed'])}{RESET}"
        )

        # 스왑 — 16GB 기기에서 렉의 실제 원인이라 눈에 띄게 둔다
        swap_frac = swap_used / swap_total if swap_total else 0.0
        swap_note = ""
        if swap_used >= 2 * 1024**3:
            swap_note = f"  {RED}{BOLD}스왑 과다 — 디스크로 밀려남{RESET}"
        elif swap_used >= 512 * 1024**2:
            swap_note = f"  {YELLOW}메모리 부족 조짐{RESET}"
        swap_val = (
            f"{human_bytes(swap_used)} / {human_bytes(swap_total)}"
            if swap_total
            else "사용 안 함"
        )
        out.append(
            f" {dpad('스왑', label_w)}{draw_bar(swap_frac, bar_w)}  "
            f"{BOLD}{swap_val}{RESET}{swap_note}"
        )

        out.append(
            f" {dpad('압박', label_w)}{pressure_color}{BOLD}{pressure_text}{RESET}  "
            f"{GRAY}메모리 압박 수준. '위험'이면 앱을 닫아야 한다{RESET}"
        )
        out.append("")

        # 프로세스 표
        name_w = max(14, cols - 34)
        # 색 코드는 폭 계산 뒤에 감싼다. 안 그러면 이스케이프 문자까지 폭으로 세서 표가 어긋난다
        cpu_hdr = rpad("CPU%", 7)
        mem_hdr = rpad("메모리", 8)
        if self.sort_key == "cpu":
            cpu_hdr = f"{BOLD}{cpu_hdr}{RESET}{HEADER_BG}"
        else:
            mem_hdr = f"{BOLD}{mem_hdr}{RESET}{HEADER_BG}"
        out.append(
            f"{HEADER_BG} {rpad('PID', 7)}  {cpu_hdr}  {mem_hdr}  "
            f"{dpad('이름', name_w)}{RESET}"
        )

        used_lines = len(out) + 2  # 표 아래 도움말 줄 확보
        limit = max(3, lines - used_lines)

        for pid, pct, rss, name in self.sorted_rows(limit):
            pct_color = level_color(pct / 100.0) if pct >= 1 else GRAY
            rss_frac = rss / mem["total"] if mem["total"] else 0.0
            rss_color = level_color(rss_frac * 4)  # 한 프로세스가 25% 먹으면 빨강
            out.append(
                f" {pid:>7}  {pct_color}{pct:>7.1f}{RESET}  "
                f"{rss_color}{human_bytes(rss):>8}{RESET}  "
                f"{dpad(name, name_w)}"
            )

        out.append("")
        sort_label = "CPU" if self.sort_key == "cpu" else "메모리"
        out.append(
            f"{GRAY} c CPU순  m 메모리순  +/- 주기조절  q 종료"
            f"   {DIM}현재 정렬: {sort_label}{RESET}"
        )
        return out

    def handle_key(self, key: str) -> bool:
        """계속 실행하면 True, 종료하면 False."""
        # 빈 문자열은 표준 입력이 닫혔다는 뜻. 안 걸러내면 select 가 계속 깨어나 CPU 를 태운다
        if key == "" or key in ("q", "Q", "\x03", "\x04"):
            return False
        if key in ("c", "C"):
            self.sort_key = "cpu"
        elif key in ("m", "M"):
            self.sort_key = "mem"
        elif key in ("+", "="):
            self.interval = min(10.0, round(self.interval + 0.5, 1))
        elif key in ("-", "_"):
            self.interval = max(0.5, round(self.interval - 0.5, 1))
        return True


def term_size():
    """창 크기. 터미널이 떨어져 나가도 죽지 않게 기본값을 둔다."""
    try:
        size = os.get_terminal_size()
        if size.columns and size.lines:
            return size
    except OSError:
        pass
    return os.terminal_size((100, 30))


def draw(lines_out):
    """깜빡임 없이 화면 갱신 — 지우고 그리지 않고 덮어쓴다."""
    frame = [CURSOR_HOME]
    for line in lines_out:
        frame.append(line + CLEAR_LINE + "\n")
    frame.append(CLEAR_BELOW)
    sys.stdout.write("".join(frame))
    sys.stdout.flush()


def run_interactive(monitor: Monitor):
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    sys.stdout.write(ALT_SCREEN_ON + CURSOR_HIDE)
    sys.stdout.flush()

    def restore(*_):
        sys.stdout.write(CURSOR_SHOW + ALT_SCREEN_OFF)
        sys.stdout.flush()
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)

    signal.signal(signal.SIGTERM, lambda *_: (restore(), sys.exit(0)))

    try:
        tty.setcbreak(fd)
        monitor.tick()  # 차분 계산의 기준점
        size = os.get_terminal_size()
        draw(monitor.render(size.columns, size.lines))

        deadline = time.monotonic() + monitor.interval
        while True:
            # 키 검사를 먼저, 조건 없이 한다. 한 장 그리는 시간이 갱신 주기보다 길어지면
            # (부하가 높을 때 흔하다) 갱신 분기에만 걸려서 키가 영영 안 읽히기 때문이다
            remaining = max(0.0, deadline - time.monotonic())
            ready, _, _ = select.select([sys.stdin], [], [], remaining)
            if ready:
                quit_now = False
                while ready:  # 밀린 키는 한 번에 다 처리한다
                    if not monitor.handle_key(sys.stdin.read(1)):
                        quit_now = True
                        break
                    ready, _, _ = select.select([sys.stdin], [], [], 0)
                if quit_now:
                    break
                # 주기를 바꿨으면 다음 갱신 시점도 다시 잡는다
                deadline = min(deadline, time.monotonic() + monitor.interval)

            if time.monotonic() >= deadline:
                monitor.tick()
                deadline = time.monotonic() + monitor.interval

            size = term_size()
            draw(monitor.render(size.columns, size.lines))
    except KeyboardInterrupt:
        pass
    finally:
        restore()


def run_once(monitor: Monitor):
    """파이프로 넘길 때 쓰는 1회 출력 모드 (색·제어문자 없음)."""
    monitor.tick()
    time.sleep(monitor.interval)
    monitor.tick()
    lines = monitor.render(100, 30)
    strip = re.compile(r"\x1b\[[0-9;]*m")
    for line in lines:
        print(strip.sub("", line).rstrip())


def main():
    parser = argparse.ArgumentParser(
        prog="msc",
        description="맥 CPU·메모리 사용량과 많이 먹는 프로세스를 터미널에 보여준다.",
    )
    parser.add_argument(
        "-i", "--interval", type=float, default=2.0, help="갱신 주기(초). 기본 2.0"
    )
    parser.add_argument(
        "-s",
        "--sort",
        choices=["cpu", "mem"],
        default="cpu",
        help="정렬 기준. 기본 cpu",
    )
    args = parser.parse_args()

    if sys.platform != "darwin":
        print("macOS 전용이다.", file=sys.stderr)
        return 1

    monitor = Monitor(max(0.5, args.interval), args.sort)
    if sys.stdout.isatty() and sys.stdin.isatty():
        run_interactive(monitor)
    else:
        run_once(monitor)
    return 0


if __name__ == "__main__":
    sys.exit(main())
