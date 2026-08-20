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
import stat
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tty
import unicodedata
import urllib.error
import urllib.request

VERSION = "1.3.0"
RAW_URL = "https://raw.githubusercontent.com/seeminglyjs/msc/main/msc.py"
REPO_URL = "https://github.com/seeminglyjs/msc"

INTERVAL_MIN = 0.5
INTERVAL_MAX = 10.0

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
GRAY_ON_HEADER = f"{ESC}[22m{ESC}[38;5;250m"
SELECT_BG = f"{ESC}[48;5;24m"
DANGER_BG = f"{ESC}[48;5;88m{ESC}[38;5;255m"
# 맨 아래 조작 줄. 누르는 키는 자판처럼 밝게 도드라지고, 설명글은 차분하게 깔린다
FOOTER_BG = f"{ESC}[48;5;236m{ESC}[38;5;250m"
FOOTER_TEXT = f"{ESC}[22m{ESC}[38;5;250m"
FOOTER_ON = f"{ESC}[1m{ESC}[38;5;80m"
KEY_BG = f"{ESC}[48;5;252m{ESC}[38;5;232m"

# 종료를 막을 프로세스. 죽이면 기기가 멈추거나 강제 재시동된다
PROTECTED_NAMES = {"kernel_task", "launchd", "WindowServer", "loginwindow"}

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



def sample_ports() -> dict:
    """{PID: [포트, ...]} — 그 프로세스가 연결을 기다리며 잡고 있는 TCP 포트.

    관리자 권한 없이 돌리면 내 계정이 띄운 것만 보인다. 다른 사용자나 시스템이
    잡은 포트는 lsof 가 아예 알려주지 않는다.
    """
    try:
        out = subprocess.run(
            ["lsof", "-nP", "-w", "-iTCP", "-sTCP:LISTEN", "-F", "pn"],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout
    except Exception:
        return {}

    found = {}
    pid = None
    for line in out.splitlines():
        tag, value = line[:1], line[1:]
        if tag == "p":
            try:
                pid = int(value)
            except ValueError:
                pid = None
        elif tag == "n" and pid is not None:
            # `*:3000`, `127.0.0.1:5432`, `[::1]:5432` 모두 마지막 토막이 포트다
            port = value.rsplit(":", 1)[-1]
            if port.isdigit():
                found.setdefault(pid, set()).add(int(port))
    return {pid: sorted(ports) for pid, ports in found.items()}


def format_ports(ports: list) -> str:
    """가장 작은 포트 하나만 적고, 더 잡고 있으면 `+N` 으로 줄인다."""
    if not ports:
        return ""
    text = f":{ports[0]}"
    if len(ports) > 1:
        text += f"+{len(ports) - 1}"
    return text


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
        self.interval_changed_at = 0.0  # 주기를 바꾼 직후 잠깐 강조하려고 기록
        self.latest_version = ""  # 새 버전 확인 결과. 별도 흐름에서 채운다
        # 프로세스 고르기와 종료 관련
        self.selected_pid = None  # 줄 번호가 아니라 PID 로 기억한다. 순위가 바뀌어도 따라가게
        self.scroll = 0
        self.visible_rows = 1
        self.ports = {}  # {PID: [포트, ...]}. lsof 결과를 담아둔다
        self.port_thread = None
        self.pending_kill = None  # 종료 확인을 기다리는 (PID, 이름)
        self.status = ("", "", 0.0)  # (문구, 색, 띄운 시각)
        self.needs_refresh = False

    def start_version_check(self):
        """새 버전 확인을 뒷전으로 돌린다. 화면이 뜨는 걸 막지 않게 하려는 것."""
        cached = read_version_cache()
        if cached:
            self.latest_version = cached
            return

        def worker():
            found = fetch_latest_version(timeout=8)
            if found:
                self.latest_version = found
                write_version_cache(found)

        threading.Thread(target=worker, daemon=True).start()

    @property
    def update_ready(self) -> bool:
        return bool(self.latest_version) and parse_version(
            self.latest_version
        ) > parse_version(VERSION)

    def refresh_ports(self):
        """lsof 는 가끔 느려서 뒷전으로 돌린다. 결과는 다음 갱신부터 보인다."""
        if self.port_thread and self.port_thread.is_alive():
            return

        def worker():
            self.ports = sample_ports()

        self.port_thread = threading.Thread(target=worker, daemon=True)
        self.port_thread.start()

    def tick(self):
        now = time.monotonic()
        procs = sample_processes()
        self.refresh_ports()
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

    def sorted_rows(self):
        idx = 1 if self.sort_key == "cpu" else 2
        return sorted(self.rows, key=lambda r: r[idx], reverse=True)

    def set_status(self, text: str, color: str = GRAY):
        self.status = (text, color, time.monotonic())

    def move_selection(self, step: int):
        rows = self.sorted_rows()
        if not rows:
            return
        pids = [r[0] for r in rows]
        if self.selected_pid in pids:
            index = pids.index(self.selected_pid) + step
        else:
            index = 0 if step >= 0 else len(pids) - 1
        index = max(0, min(len(pids) - 1, index))
        self.selected_pid = pids[index]

        # 고른 줄이 화면 밖으로 나가면 따라 굴린다
        if index < self.scroll:
            self.scroll = index
        elif index >= self.scroll + self.visible_rows:
            self.scroll = index - self.visible_rows + 1

    def request_kill(self):
        """확인 단계로 넘긴다. 여기서 막을 건 미리 막는다."""
        rows = self.sorted_rows()
        target = next((r for r in rows if r[0] == self.selected_pid), None)
        if target is None:
            self.set_status("먼저 ↑ ↓ 로 프로세스를 고르라", YELLOW)
            return
        pid, _, _, name = target
        if pid <= 1 or name in PROTECTED_NAMES:
            self.set_status(f"{name} 은 시스템이 돌아가는 데 필요하다. 종료 못 한다", RED)
            return
        if pid == os.getpid():
            self.set_status("msc 자신이다. 끄려면 q 를 눌러라", YELLOW)
            return
        self.pending_kill = (pid, name)

    def do_kill(self, force: bool):
        pid, name = self.pending_kill
        self.pending_kill = None
        sig = signal.SIGKILL if force else signal.SIGTERM
        how = "강제 종료" if force else "종료 요청"
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            self.set_status(f"PID {pid} {name} 은 이미 없다", GRAY)
        except PermissionError:
            self.set_status(
                f"PID {pid} {name} 종료 권한이 없다. 다른 사용자나 시스템의 것이다", RED
            )
        except OSError as exc:
            self.set_status(f"PID {pid} {name} 종료 실패 ({exc})", RED)
        else:
            self.set_status(f"PID {pid} {name} 에 {how} 보냄", GREEN)
            self.needs_refresh = True

    def render(self, cols: int, lines: int) -> str:
        cols = max(52, cols)
        mem = self.mem
        swap_used, swap_total, pressure_text, pressure_color = self.swap
        load = self.load

        bar_w = max(12, min(28, cols - 44))
        label_w = 7
        out = []

        # 제목 줄
        # 폭 계산은 색 코드를 뺀 순수 글자로만 한다. 오른쪽 정보가 먼저고, 남는 자리에 기기 이름을 넣는다
        rate_note = ""
        if self.interval >= INTERVAL_MAX:
            rate_note = " (최대)"
        elif self.interval <= INTERVAL_MIN:
            rate_note = " (최소)"
        rate = f"{self.interval:.1f}초{rate_note}"
        # 방금 +/- 로 바꿨으면 잠깐 노랗게 띄워서 눈에 걸리게 한다
        just_changed = time.monotonic() - self.interval_changed_at < 1.5
        rate_color = f"{YELLOW}{BOLD}" if just_changed else BOLD
        right = f"{time.strftime('%H:%M:%S')}  갱신 {rate} "
        name = f" msc {VERSION}  "
        brand_w = cols - dwidth(name) - dwidth(right) - 2
        brand = dtrunc(CPU_BRAND, brand_w) if brand_w >= 6 else ""
        pad = max(1, cols - dwidth(name) - dwidth(brand) - dwidth(right))
        out.append(
            f"{HEADER_BG}{BOLD}{name}{RESET}{HEADER_BG}{brand}"
            f"{' ' * pad}{BOLD}{time.strftime('%H:%M:%S')}{RESET}{HEADER_BG}  "
            f"{GRAY_ON_HEADER}갱신 {rate_color}{rate} {RESET}"
        )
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
        # 포트 칸은 자리가 있을 때만 낸다. 좁은 창에서는 이름이 먼저다
        port_w = 9 if cols >= 76 else 0
        name_w = max(14, cols - 34 - (port_w + 2 if port_w else 0))
        # 색 코드는 폭 계산 뒤에 감싼다. 안 그러면 이스케이프 문자까지 폭으로 세서 표가 어긋난다
        cpu_hdr = rpad("CPU%", 7)
        mem_hdr = rpad("메모리", 8)
        if self.sort_key == "cpu":
            cpu_hdr = f"{BOLD}{cpu_hdr}{RESET}{HEADER_BG}"
        else:
            mem_hdr = f"{BOLD}{mem_hdr}{RESET}{HEADER_BG}"
        port_hdr = f"{dpad('포트', port_w)}  " if port_w else ""
        out.append(
            f"{HEADER_BG} {rpad('PID', 7)}  {cpu_hdr}  {mem_hdr}  "
            f"{port_hdr}{dpad('이름', name_w)}{RESET}"
        )

        used_lines = len(out) + 2  # 표 아래 상태 줄과 도움말 줄 확보
        limit = max(3, lines - used_lines)
        self.visible_rows = limit

        rows = self.sorted_rows()
        # 고른 줄이 목록 밖으로 나가지 않게 굴림 위치를 다듬는다
        self.scroll = max(0, min(self.scroll, max(0, len(rows) - limit)))
        window = rows[self.scroll : self.scroll + limit]

        # 몇 번째를 보고 있는지 알리는 꼬리표. 마지막 줄에 그냥 붙이면 줄이 창 폭을
        # 넘어 다음 줄로 접히고, 그만큼 화면이 밀려 올라간다. 그래서 그 줄만
        # 이름 칸을 미리 좁혀 자리를 만들어 둔다
        count_note = ""
        if len(rows) > limit:
            shown = f"{self.scroll + 1}–{min(self.scroll + limit, len(rows))}"
            count_note = f" {shown}/{len(rows)}"

        for idx, (pid, pct, rss, name) in enumerate(window):
            last_row = idx == len(window) - 1
            col_w = max(6, name_w - dwidth(count_note)) if last_row else name_w
            chosen = pid == self.selected_pid
            pct_color = level_color(pct / 100.0) if pct >= 1 else GRAY
            rss_frac = rss / mem["total"] if mem["total"] else 0.0
            rss_color = level_color(rss_frac * 4)  # 한 프로세스가 25% 먹으면 빨강
            mark = "›" if chosen else " "
            port_cell = ""
            if port_w:
                port_text = format_ports(self.ports.get(pid, []))
                port_color = CYAN if port_text else DIM
                port_cell = (
                    f"{port_color}{dpad(port_text, port_w)}{RESET}"
                    f"{SELECT_BG if chosen else ''}  "
                )
            body = (
                f"{mark}{pid:>7}  {pct_color}{pct:>7.1f}{RESET}"
                f"{SELECT_BG if chosen else ''}  "
                f"{rss_color}{human_bytes(rss):>8}{RESET}"
                f"{SELECT_BG if chosen else ''}  {port_cell}{dpad(name, col_w)}"
            )
            line = f"{SELECT_BG}{BOLD}{body}{RESET}" if chosen else body
            if last_row and count_note:
                line += f"{GRAY}{count_note}{RESET}"
            out.append(line)

        # 알림 줄. 없으면 빈 줄로 남겨 아래 도움말 위치가 흔들리지 않게 한다
        text, color, shown_at = self.status
        if text and time.monotonic() - shown_at < 5.0:
            out.append(f"{color} {dtrunc(text, cols - 2)}{RESET}")
        elif self.update_ready:
            # 알릴 말이 없을 때만. 조작 줄에 끼워 넣으면 '누를 것'과 섞여 헷갈린다
            note = f"새 버전 {self.latest_version} 이 있다 — 끄고 msc --update"
            out.append(f"{CYAN}{BOLD} {dtrunc(note, cols - 2)}{RESET}")
        else:
            out.append("")

        if self.pending_kill:
            pid, name = self.pending_kill
            keys, keys_w = "", 0
            for key, label in (("y", "종료"), ("f", "강제"), ("n", "취소")):
                keys += f"{KEY_BG}{BOLD} {key} {RESET}{DANGER_BG}{BOLD} {label}  "
                keys_w += dwidth(key) + dwidth(label) + 5
            question = f" {dtrunc(name, max(10, cols - keys_w - 22))} (PID {pid}) 를 종료한다"
            out.append(
                f"{DANGER_BG}{BOLD}{dpad(question, max(1, cols - keys_w))}{keys}{RESET}"
            )
            return out

        # 조작 줄. 누르는 키는 자판 모양으로, 설명글은 그 옆에 차분하게 둔다.
        # 갱신 주기·정렬 같은 '지금 상태'는 제목 줄과 표 머리에 이미 있으니
        # 여기서는 빼서, 이 줄은 오로지 '누를 것'만 남게 한다
        keys = [
            ("↑↓", "고르기", False),
            ("k", "종료시키기", False),
            ("c", "CPU순", self.sort_key == "cpu"),
            ("m", "메모리순", self.sort_key == "mem"),
            ("+/-", "갱신", False),
            ("q", "나가기", False),
        ]
        # 설명글까지 다 넣으면 좁은 창에서 뒤쪽 키(q 나가기)가 통째로 잘린다.
        # 그럴 땐 설명글만 접고 키는 하나도 빠뜨리지 않는다
        full_w = 1 + sum(dwidth(k) + dwidth(label) + 5 for k, label, _ in keys)
        with_labels = full_w <= cols

        bar = [FOOTER_BG, " "]
        used = 1
        for key, label, active in keys:
            bar.append(f"{KEY_BG}{BOLD} {key} {RESET}{FOOTER_BG}")
            used += dwidth(key) + 2
            if with_labels:
                bar.append(f" {FOOTER_ON if active else FOOTER_TEXT}{label}{FOOTER_TEXT}")
                used += 1 + dwidth(label)
            elif active:  # 설명글이 빠져도 지금 정렬 기준은 표시해 준다
                bar.append(f"{FOOTER_ON}·{FOOTER_TEXT}")
                used += 1
            bar.append("  ")
            used += 2
        bar.append(" " * max(0, cols - used))
        bar.append(RESET)
        out.append("".join(bar))
        return out

    def handle_key(self, key: str) -> bool:
        """계속 실행하면 True, 종료하면 False."""
        # 빈 문자열은 표준 입력이 닫혔다는 뜻. 안 걸러내면 select 가 계속 깨어나 CPU 를 태운다
        if key == "":
            return False

        # 종료 확인 중에는 다른 키를 다 막는다. 실수로 딴 걸 눌러 진행되면 안 된다
        if self.pending_kill:
            if key == "y":
                self.do_kill(force=False)
            elif key == "f":
                self.do_kill(force=True)
            else:
                pid, name = self.pending_kill
                self.pending_kill = None
                self.set_status(f"PID {pid} {name} 종료를 취소했다", GRAY)
            return True

        if key in ("q", "Q", "\x03", "\x04"):
            return False
        if key == "UP":
            self.move_selection(-1)
        elif key == "DOWN":
            self.move_selection(1)
        elif key in ("k", "K"):
            self.request_kill()
        elif key == "ESC":
            self.selected_pid = None
        elif key in ("c", "C"):
            self.sort_key = "cpu"
        elif key in ("m", "M"):
            self.sort_key = "mem"
        elif key in ("+", "="):
            self.interval = min(INTERVAL_MAX, round(self.interval + 0.5, 1))
            self.interval_changed_at = time.monotonic()
        elif key in ("-", "_"):
            self.interval = max(INTERVAL_MIN, round(self.interval - 0.5, 1))
            self.interval_changed_at = time.monotonic()
        return True


ARROW_KEYS = {"A": "UP", "B": "DOWN", "C": "RIGHT", "D": "LEFT"}
STDIN_FD = 0
_key_buffer = bytearray()


def key_waiting(timeout: float) -> bool:
    """누른 키가 남아 있는지 본다. 아직 안 꺼낸 게 있으면 기다리지 않는다."""
    if _key_buffer:
        return True
    ready, _, _ = select.select([STDIN_FD], [], [], timeout)
    return bool(ready)


def read_key() -> str:
    """키 하나를 꺼낸다. 방향키는 여러 바이트로 오므로 묶어서 이름으로 돌려준다.

    sys.stdin 대신 파일 서술자에서 직접 읽는다. sys.stdin.read(1) 은 방향키
    세 바이트를 한꺼번에 파이썬 안쪽에 담아두고 한 글자만 돌려주는데, 그러면
    select 가 남은 바이트를 못 보고 '입력 없음'이라 답해 방향키가 씹힌다.
    """
    if not _key_buffer:
        try:
            data = os.read(STDIN_FD, 32)
        except OSError:
            return ""
        if not data:
            return ""  # 표준 입력이 닫혔다
        _key_buffer.extend(data)

    if _key_buffer[:2] == b"\x1b[" and len(_key_buffer) >= 3:
        code = chr(_key_buffer[2])
        del _key_buffer[:3]
        return ARROW_KEYS.get(code, "")
    if _key_buffer[:1] == b"\x1b":
        del _key_buffer[:1]
        return "ESC"
    char = chr(_key_buffer[0])
    del _key_buffer[:1]
    return char


def term_size():
    """창 크기. 터미널이 떨어져 나가도 죽지 않게 기본값을 둔다."""
    try:
        size = os.get_terminal_size()
        if size.columns and size.lines:
            return size
    except OSError:
        pass
    return os.terminal_size((100, 30))


ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")


def clip(s: str, width: int) -> str:
    """색 코드는 폭으로 세지 않고 남긴 채, 표시 폭 기준으로 자른다.

    한 줄이라도 창 폭을 넘으면 터미널이 다음 줄로 접어 화면을 밀어 올린다.
    색 코드를 남기는 이유는 끝에 붙은 RESET 이 잘려나가면 그 뒤 화면 전체가
    같은 색으로 물들기 때문이다.
    """
    out, used, i = [], 0, 0
    while i < len(s):
        m = ANSI_RE.match(s, i)
        if m:
            out.append(m.group())
            i = m.end()
            continue
        ch = s[i]
        i += 1
        w = 0 if unicodedata.combining(ch) else (
            2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        )
        if used + w > width:
            continue
        out.append(ch)
        used += w
    return "".join(out)


def draw(lines_out, cols: int, rows: int):
    """깜빡임 없이 화면 갱신 — 지우고 그리지 않고 덮어쓴다.

    마지막 줄 뒤에는 줄바꿈을 찍지 않는다. 화면 맨 아래 칸에서 줄바꿈을 보내면
    터미널이 화면을 한 줄 밀어 올리고, 밀려난 제목줄이 스크롤 기록에 쌓인다.
    그래서 위로 굴려 보면 옛 화면 조각이 잔뜩 남아 있었다.
    줄 수도 화면 높이로 자른다 — 창이 아주 낮으면 render 가 더 만들 수 있다.
    """
    lines_out = [clip(line, cols) for line in lines_out[: max(1, rows)]]
    frame = [CURSOR_HOME, (CLEAR_LINE + "\n").join(lines_out), CLEAR_LINE, CLEAR_BELOW]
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
        draw(monitor.render(size.columns, size.lines), size.columns, size.lines)

        deadline = time.monotonic() + monitor.interval
        while True:
            # 키 검사를 먼저, 조건 없이 한다. 한 장 그리는 시간이 갱신 주기보다 길어지면
            # (부하가 높을 때 흔하다) 갱신 분기에만 걸려서 키가 영영 안 읽히기 때문이다
            remaining = max(0.0, deadline - time.monotonic())
            if key_waiting(remaining):
                quit_now = False
                while key_waiting(0):  # 밀린 키는 한 번에 다 처리한다
                    if not monitor.handle_key(read_key()):
                        quit_now = True
                        break
                if quit_now:
                    break
                # 주기를 바꿨으면 다음 갱신 시점도 다시 잡는다
                deadline = min(deadline, time.monotonic() + monitor.interval)

            if monitor.needs_refresh:
                # 프로세스를 종료시킨 직후. 목록에서 바로 빠지게 즉시 다시 읽는다
                monitor.needs_refresh = False
                monitor.tick()
                deadline = time.monotonic() + monitor.interval

            if time.monotonic() >= deadline:
                monitor.tick()
                deadline = time.monotonic() + monitor.interval

            size = term_size()
            draw(monitor.render(size.columns, size.lines), size.columns, size.lines)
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


CACHE_FILE = os.path.expanduser("~/.cache/msc/version")
CACHE_MAX_AGE = 86400  # 하루에 한 번만 물어본다


def open_raw(timeout: int):
    """깃허브 raw 파일을 연다.

    raw 서버는 응답에 max-age=300 을 달아 최대 5분간 예전 내용을 돌려준다.
    익명 요청에는 캐시 무시 헤더도 질의 문자열도 안 먹혀서, 방금 올린 버전은
    5분쯤 뒤에야 보인다. 아래 헤더는 중간 프록시용이고 raw 서버는 무시한다.
    """
    request = urllib.request.Request(
        RAW_URL,
        headers={
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
            "User-Agent": f"msc/{VERSION}",
        },
    )
    return urllib.request.urlopen(request, timeout=timeout)


def fetch_latest_version(timeout: int = 20) -> str:
    """깃허브에 올라간 파일에서 버전 문자열만 뽑는다. 실패하면 빈 문자열."""
    try:
        with open_raw(timeout) as resp:
            head = resp.read(4096).decode("utf-8", "replace")
    except Exception:
        return ""
    found = re.search(r'^VERSION = "([^"]+)"', head, re.M)
    return found.group(1) if found else ""


def read_version_cache() -> str:
    """하루 안에 확인한 결과가 있으면 그걸 쓴다. 없으면 빈 문자열."""
    try:
        if time.time() - os.path.getmtime(CACHE_FILE) > CACHE_MAX_AGE:
            return ""
        with open(CACHE_FILE, encoding="utf-8") as fp:
            return fp.read().strip()
    except OSError:
        return ""


def write_version_cache(value: str) -> None:
    try:
        os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
        with open(CACHE_FILE, "w", encoding="utf-8") as fp:
            fp.write(value)
    except OSError:
        pass  # 저장 실패는 무시한다. 다음에 다시 물어보면 그만


def parse_version(raw: str) -> tuple:
    """'1.2.3' 을 비교 가능한 숫자 묶음으로. 못 읽으면 (0,) 을 준다."""
    try:
        return tuple(int(part) for part in raw.split("."))
    except ValueError:
        return (0,)


def self_update(check_only: bool = False) -> int:
    """깃허브의 최신 파일을 받아 자기 자신을 덮어쓴다."""
    target = os.path.realpath(os.path.abspath(__file__))
    print(f"설치 위치  {target}")
    print(f"현재 버전  {VERSION}")
    print(f"확인 주소  {RAW_URL}")

    try:
        with open_raw(20) as resp:
            payload = resp.read()
    except urllib.error.HTTPError as exc:
        print(f"\n실패: 서버가 {exc.code} 로 거절했다. 레포가 비공개거나 주소가 바뀌었다.")
        return 1
    except Exception as exc:
        print(f"\n실패: 내려받지 못했다 ({exc}). 인터넷 연결을 확인해라.")
        return 1

    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        print("\n실패: 받은 파일이 깨져 있다.")
        return 1

    found = re.search(r'^VERSION = "([^"]+)"', text, re.M)
    latest = found.group(1) if found else ""
    print(f"최신 버전  {latest or '표시 없음'}")

    with open(target, "rb") as fp:
        current = fp.read()

    if current == payload:
        print("\n이미 최신이다. 받을 것 없음.")
        return 0
    if not latest:
        print("\n받은 파일에 버전 표시가 없다. 안전하게 덮어쓰지 않는다.")
        print(f"직접 확인해라: {REPO_URL}")
        return 1
    if parse_version(latest) < parse_version(VERSION):
        print(f"\n서버 쪽이 더 낮다 ({latest} < {VERSION}). 덮어쓰지 않는다.")
        return 1
    if check_only:
        print(f"\n새 버전 {latest} 이 있다. 받으려면: msc --update")
        return 0

    # 문법이 깨진 파일로 덮어쓰면 프로그램이 아예 안 열린다. 미리 검사한다
    try:
        compile(text, target, "exec")
    except SyntaxError as exc:
        print(f"\n실패: 받은 파일에 문법 오류가 있다 ({exc}). 덮어쓰지 않는다.")
        return 1

    folder = os.path.dirname(target)
    try:
        # 같은 폴더에 임시로 쓴 뒤 한 번에 바꿔치기한다. 도중에 끊겨도 원본이 안 깨진다
        handle, temp = tempfile.mkstemp(dir=folder, prefix=".msc-update-")
        with os.fdopen(handle, "wb") as fp:
            fp.write(payload)
        os.chmod(temp, os.stat(target).st_mode | stat.S_IRUSR | stat.S_IWUSR)
        backup = target + ".bak"
        with open(backup, "wb") as fp:
            fp.write(current)
        os.replace(temp, target)
    except PermissionError:
        print(f"\n실패: {target} 에 쓸 권한이 없다. 이렇게 다시 해라:")
        print(f"  sudo python3 {target} --update")
        return 1
    except OSError as exc:
        print(f"\n실패: 파일을 바꾸지 못했다 ({exc}).")
        return 1

    print(f"\n{VERSION} → {latest} 로 바꿨다.")
    print(f"이전 버전은 {backup} 에 남겨뒀다. 문제 없으면 지워도 된다.")
    return 0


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
    parser.add_argument(
        "-u", "--update", action="store_true", help="깃허브에서 최신 버전으로 갱신"
    )
    parser.add_argument(
        "--check-update", action="store_true", help="갱신할 게 있는지 확인만 한다"
    )
    parser.add_argument(
        "-v", "--version", action="version", version=f"msc {VERSION}  {REPO_URL}"
    )
    parser.add_argument(
        "--no-check", action="store_true", help="실행할 때 새 버전 확인을 건너뛴다"
    )
    args = parser.parse_args()

    if args.update or args.check_update:
        return self_update(check_only=args.check_update)

    if sys.platform != "darwin":
        print("macOS 전용이다.", file=sys.stderr)
        return 1

    interval = min(INTERVAL_MAX, max(INTERVAL_MIN, args.interval))
    monitor = Monitor(interval, args.sort)
    if not args.no_check:
        monitor.start_version_check()
    if sys.stdout.isatty() and sys.stdin.isatty():
        run_interactive(monitor)
    else:
        run_once(monitor)
    return 0


if __name__ == "__main__":
    sys.exit(main())
