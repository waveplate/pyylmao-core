import json
import os
import re
import sys
from typing import Dict, List, Optional, Tuple, Union

# =============================================================================
# CONSTANTS & PALETTES
# =============================================================================

# IRC Control Codes
IRC_BOLD = '\x02'
IRC_ITALIC = '\x1d'
IRC_UNDERLINE = '\x1f'
IRC_STRIKETHROUGH = '\x1e'
IRC_REVERSE = '\x16'
IRC_RESET = '\x0f'
IRC_COLOR = '\x03'

# ANSI Escape Helper
ESC = "\x1b"
SGR_RE = re.compile(r"\x1b\[([0-9;:]*)m")

# IRC color palette with 99 colors (index corresponds to IRC color code)
IRC99 = [
    0xffffff, 0x000000, 0x00007f, 0x009300, 0xff0000, 0x7f0000, 0x9c009c, 0xfc7f00,
    0xffff00, 0x00fc00, 0x009393, 0x00ffff, 0x0000fc, 0xff00ff, 0x555555, 0xaaaaaa,
    0x470000, 0x472100, 0x474700, 0x324700, 0x004700, 0x00472c, 0x004747, 0x002747,
    0x000047, 0x2e0047, 0x470047, 0x47002a, 0x740000, 0x743a00, 0x747400, 0x517400,
    0x007400, 0x007449, 0x007474, 0x004074, 0x000074, 0x4b0074, 0x740074, 0x740045,
    0xb50000, 0xb56300, 0xb5b500, 0x7db500, 0x00b500, 0x00b571, 0x00b5b5, 0x0063b5,
    0x0000b5, 0x7500b5, 0xb500b5, 0xb5006b, 0xff0000, 0xff8c00, 0xffff00, 0xb2ff00,
    0x00ff00, 0x00ffa0, 0x00ffff, 0x008cff, 0x0000ff, 0xa500ff, 0xff00ff, 0xff0098,
    0xff5959, 0xffb459, 0xffff71, 0xcfff60, 0x6fff6f, 0x65ffc9, 0x6dffff, 0x59b4ff,
    0x5959ff, 0xc459ff, 0xff66ff, 0xff59bc, 0xff9c9c, 0xffd39c, 0xffff9c, 0xe2ff9c,
    0x9cff9c, 0x9cffdb, 0x9cffff, 0x9cd3ff, 0x9c9cff, 0xdc9cff, 0xff9cff, 0xff94d3,
    0x000000, 0x131313, 0x282828, 0x363636, 0x4d4d4d, 0x656565, 0x818181, 0x9f9f9f,
    0xbcbcbc, 0xe2e2e2, 0xffffff,
]

# Standard 256-color ANSI palette
ANSI256 = [
    0x000000, 0x800000, 0x008000, 0x808000, 0x000080, 0x800080, 0x008080, 0xc0c0c0,
    0x808080, 0xff0000, 0x00ff00, 0xffff00, 0x0000ff, 0xff00ff, 0x00ffff, 0xffffff,
    0x000000, 0x00005f, 0x000087, 0x0000af, 0x0000d7, 0x0000ff, 0x005f00, 0x005f5f,
    0x005f87, 0x005faf, 0x005fd7, 0x005fff, 0x008700, 0x00875f, 0x008787, 0x0087af,
    0x0087d7, 0x0087ff, 0x00af00, 0x00af5f, 0x00af87, 0x00afaf, 0x00afd7, 0x00afff,
    0x00d700, 0x00d75f, 0x00d787, 0x00d7af, 0x00d7d7, 0x00d7ff, 0x00ff00, 0x00ff5f,
    0x00ff87, 0x00ffaf, 0x00ffd7, 0x00ffff, 0x5f0000, 0x5f005f, 0x5f0087, 0x5f00af,
    0x5f00d7, 0x5f00ff, 0x5f5f00, 0x5f5f5f, 0x5f5f87, 0x5f5faf, 0x5f5fd7, 0x5f5fff,
    0x5f8700, 0x5f875f, 0x5f8787, 0x5f87af, 0x5f87d7, 0x5f87ff, 0x5faf00, 0x5faf5f,
    0x5faf87, 0x5fafaf, 0x5fafd7, 0x5fafff, 0x5fd700, 0x5fd75f, 0x5fd787, 0x5fd7af,
    0x5fd7d7, 0x5fd7ff, 0x5fff00, 0x5fff5f, 0x5fff87, 0x5fffaf, 0x5fffd7, 0x5fffff,
    0x870000, 0x87005f, 0x870087, 0x8700af, 0x8700d7, 0x8700ff, 0x875f00, 0x875f5f,
    0x875f87, 0x875faf, 0x875fd7, 0x875fff, 0x878700, 0x87875f, 0x878787, 0x8787af,
    0x8787d7, 0x8787ff, 0x87af00, 0x87af5f, 0x87af87, 0x87afaf, 0x87afd7, 0x87afff,
    0x87d700, 0x87d75f, 0x87d787, 0x87d7af, 0x87d7d7, 0x87d7ff, 0x87ff00, 0x87ff5f,
    0x87ff87, 0x87ffaf, 0x87ffd7, 0x87ffff, 0xaf0000, 0xaf005f, 0xaf0087, 0xaf00af,
    0xaf00d7, 0xaf00ff, 0xaf5f00, 0xaf5f5f, 0xaf5f87, 0xaf5faf, 0xaf5fd7, 0xaf5fff,
    0xaf8700, 0xaf875f, 0xaf8787, 0xaf87af, 0xaf87d7, 0xaf87ff, 0xafaf00, 0xafaf5f,
    0xafaf87, 0xafafaf, 0xafafd7, 0xafafff, 0xafd700, 0xafd75f, 0xafd787, 0xafd7af,
    0xafd7d7, 0xafd7ff, 0xafff00, 0xafff5f, 0xafff87, 0xafffaf, 0xafffd7, 0xafffff,
    0xd70000, 0xd7005f, 0xd70087, 0xd700af, 0xd700d7, 0xd700ff, 0xd75f00, 0xd75f5f,
    0xd75f87, 0xd75faf, 0xd75fd7, 0xd75fff, 0xd78700, 0xd7875f, 0xd78787, 0xd787af,
    0xd787d7, 0xd787ff, 0xd7af00, 0xd7af5f, 0xd7af87, 0xd7afaf, 0xd7afd7, 0xd7afff,
    0xd7d700, 0xd7d75f, 0xd7d787, 0xd7d7af, 0xd7d7d7, 0xd7d7ff, 0xd7ff00, 0xd7ff5f,
    0xd7ff87, 0xd7ffaf, 0xd7ffd7, 0xd7ffff, 0xff0000, 0xff005f, 0xff0087, 0xff00af,
    0xff00d7, 0xff00ff, 0xff5f00, 0xff5f5f, 0xff5f87, 0xff5faf, 0xff5fd7, 0xff5fff,
    0xff8700, 0xff875f, 0xff8787, 0xff87af, 0xff87d7, 0xff87ff, 0xffaf00, 0xffaf5f,
    0xffaf87, 0xffafaf, 0xffafd7, 0xffafff, 0xffd700, 0xffd75f, 0xffd787, 0xffd7af,
    0xffd7d7, 0xffd7ff, 0xffff00, 0xffff5f, 0xffff87, 0xffffaf, 0xffffd7, 0xffffff,
    0x080808, 0x121212, 0x1c1c1c, 0x262626, 0x303030, 0x3a3a3a, 0x444444, 0x4e4e4e,
    0x585858, 0x626262, 0x6c6c6c, 0x767676, 0x808080, 0x8a8a8a, 0x949494, 0x9e9e9e,
    0xa8a8a8, 0xb2b2b2, 0xbcbcbc, 0xc6c6c6, 0xd0d0d0, 0xdadada, 0xe4e4e4, 0xeeeeee,
]

# =============================================================================
# COLOR MATH & CACHING (From Script 1)
# =============================================================================

CACHE_DIR = os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache"))
CACHE_PATH = os.path.join(CACHE_DIR, "ansi2irc", "lookup.json")
CACHE_VERSION = 1

def unpack_rgb(rgb: int) -> Tuple[int, int, int]:
    return ((rgb >> 16) & 0xFF, (rgb >> 8) & 0xFF, (rgb >> 0) & 0xFF)

def is_near_grayscale(col: int, tolerance: int) -> bool:
    r, g, b = unpack_rgb(col)
    return max(r, g, b) - min(r, g, b) <= tolerance

def sq_distance(a: int, b: int) -> int:
    ar, ag, ab = unpack_rgb(a)
    br, bg, bb = unpack_rgb(b)
    dr = ar - br; dg = ag - bg; db = ab - bb
    return dr * dr + dg * dg + db * db

def nearest_in_palette(col: int, palette: List[int], mask: Optional[List[bool]] = None) -> int:
    best_i = 0
    best_d = 1 << 62
    for i, p in enumerate(palette):
        if mask is not None and not mask[i]:
            continue
        d = sq_distance(col, p)
        if d < best_d:
            best_d = d
            best_i = i
            if d == 0: break
    return best_i

def nearest_distinct(col: int, palette: List[int], tolerance: int) -> Optional[int]:
    best_i: Optional[int] = None
    best_d = 1 << 62
    for i, p in enumerate(palette):
        if is_near_grayscale(p, tolerance):
            continue
        d = sq_distance(col, p)
        if d < best_d:
            best_d = d
            best_i = i
            if d == 0: break
    return best_i

def build_lookup_tables(tolerance: int) -> Dict[str, List[int]]:
    irc_is_gray = [is_near_grayscale(c, tolerance) for c in IRC99]
    ansi_is_gray = [is_near_grayscale(c, tolerance) for c in ANSI256]

    # ANSI -> IRC (Used for ansi2irc)
    ansi_to_irc: List[int] = [0] * len(ANSI256)
    for i, col in enumerate(ANSI256):
        if ansi_is_gray[i]:
            mask = irc_is_gray
            ansi_to_irc[i] = nearest_in_palette(col, IRC99, mask)
        else:
            j = nearest_distinct(col, IRC99, tolerance)
            ansi_to_irc[i] = j if j is not None else nearest_in_palette(col, IRC99)
            
    return {
        "tolerance": tolerance,
        "version": CACHE_VERSION,
        "ansi_to_irc": ansi_to_irc,
    }

def load_or_build_tables(tolerance: int, use_cache: bool) -> Dict[str, List[int]]:
    # Try loading from file
    if use_cache and os.path.exists(CACHE_PATH):
        try:
            with open(CACHE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if (isinstance(data, dict) and data.get("version") == CACHE_VERSION 
                    and data.get("tolerance") == tolerance 
                    and isinstance(data.get("ansi_to_irc"), list)):
                return data
        except Exception:
            pass 

    # Rebuild
    data = build_lookup_tables(tolerance)
    if use_cache:
        try:
            os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
            tmp = CACHE_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(tmp, CACHE_PATH)
        except Exception:
            pass
    return data

# Global memory cache for ansi2irc
_LOOKUP_CACHE: Dict[int, Dict[str, List[int]]] = {}

def _get_ansi2irc_map(tolerance: int, use_cache: bool) -> List[int]:
    if tolerance not in _LOOKUP_CACHE:
        _LOOKUP_CACHE[tolerance] = load_or_build_tables(tolerance, use_cache)
    return _LOOKUP_CACHE[tolerance]["ansi_to_irc"]

def _rgb_to_irc_code(rgb: int, tolerance: int) -> int:
    # Helper for TrueColor ANSI conversion
    gray = is_near_grayscale(rgb, tolerance)
    irc_is_gray = [is_near_grayscale(c, tolerance) for c in IRC99]
    if gray:
        return nearest_in_palette(rgb, IRC99, mask=irc_is_gray)
    j = nearest_distinct(rgb, IRC99, tolerance)
    return j if j is not None else nearest_in_palette(rgb, IRC99)


# =============================================================================
# NAIVE MAPPING FOR IRC2ANSI (From Script 2)
# =============================================================================
# We keep this separate to preserve the exact behavior of Script 2 for irc2ansi
# which uses simple euclidean distance without the luma/chroma separation logic.

def _precompute_naive_map():
    mapping = []
    for irc_int in IRC99:
        min_dist = float('inf')
        best_idx = -1
        for i, ansi_int in enumerate(ANSI256):
            dist = sq_distance(irc_int, ansi_int)
            if dist < min_dist:
                min_dist = dist
                best_idx = i
        mapping.append(best_idx)
    return mapping

_NAIVE_IRC_TO_ANSI_MAP = _precompute_naive_map()


# =============================================================================
# FUNCTION: IRC -> ANSI
# =============================================================================

class _AnsiState:
    """Manages the current ANSI formatting state (Private helper for irc2ansi)."""
    def __init__(self):
        self.bold = False
        self.italic = False
        self.underline = False
        self.strike = False
        self.reverse = False
        self.fg = None
        self.bg = None

    def get_escape_code(self):
        parts = []
        if self.bold: parts.append('1')
        if self.italic: parts.append('3')
        if self.underline: parts.append('4')
        if self.strike: parts.append('9')
        if self.reverse: parts.append('7')
        if self.fg is not None: parts.append(f'38;5;{self.fg}')
        if self.bg is not None: parts.append(f'48;5;{self.bg}')
        if not parts: return "\x1b[0m"
        return f"\x1b[{';'.join(parts)}m"

def irc2ansi(irc_text: str) -> str:
    """
    Converts a string containing IRC formatting codes to an ANSI-formatted string.
    Preserves original behavior: newline resets attributes but re-applies them on next line.
    """
    output = []
    state = _AnsiState()
    i = 0
    n = len(irc_text)

    while i < n:
        char = irc_text[i]

        if char == IRC_BOLD:
            state.bold = not state.bold
            output.append("\x1b[1m" if state.bold else "\x1b[22m")
            i += 1
        elif char == IRC_ITALIC:
            state.italic = not state.italic
            output.append("\x1b[3m" if state.italic else "\x1b[23m")
            i += 1
        elif char == IRC_UNDERLINE:
            state.underline = not state.underline
            output.append("\x1b[4m" if state.underline else "\x1b[24m")
            i += 1
        elif char == IRC_STRIKETHROUGH:
            state.strike = not state.strike
            output.append("\x1b[9m" if state.strike else "\x1b[29m")
            i += 1
        elif char == IRC_REVERSE:
            state.reverse = not state.reverse
            output.append("\x1b[7m" if state.reverse else "\x1b[27m")
            i += 1
        elif char == IRC_RESET:
            # Targeted reset
            seqs = []
            if state.bold: seqs.append('22'); state.bold = False
            if state.italic: seqs.append('23'); state.italic = False
            if state.underline: seqs.append('24'); state.underline = False
            if state.strike: seqs.append('29'); state.strike = False
            if state.reverse: seqs.append('27'); state.reverse = False
            if state.fg is not None: seqs.append('39'); state.fg = None
            if state.bg is not None: seqs.append('49'); state.bg = None
            if seqs: output.append(f"\x1b[{';'.join(seqs)}m")
            i += 1
        elif char == IRC_COLOR:
            i += 1
            # Parse Foreground
            fg_str = ""
            if i < n and irc_text[i].isdigit():
                fg_str += irc_text[i]; i += 1
                if i < n and irc_text[i].isdigit():
                    fg_str += irc_text[i]; i += 1
            
            if fg_str:
                fg_code = int(fg_str)
                if 0 <= fg_code < len(IRC99):
                    state.fg = _NAIVE_IRC_TO_ANSI_MAP[fg_code]
                
                # Parse Background
                if i < n and irc_text[i] == ',':
                    i += 1
                    bg_str = ""
                    if i < n and irc_text[i].isdigit():
                        bg_str += irc_text[i]; i += 1
                        if i < n and irc_text[i].isdigit():
                            bg_str += irc_text[i]; i += 1
                    if bg_str:
                        bg_code = int(bg_str)
                        if 0 <= bg_code < len(IRC99):
                            state.bg = _NAIVE_IRC_TO_ANSI_MAP[bg_code]
                output.append(state.get_escape_code())
            else:
                # Reset Color Only
                seqs = []
                if state.fg is not None: seqs.append('39')
                if state.bg is not None: seqs.append('49')
                state.fg = None; state.bg = None
                if seqs: output.append(f"\x1b[{';'.join(seqs)}m")

        else:
            output.append(char)
            if char == '\n':
                # Reset for terminal safety, re-apply for logical continuity
                has_any = any([state.bold, state.italic, state.underline, state.strike, state.reverse, state.fg is not None, state.bg is not None])
                if has_any:
                    output.append("\x1b[0m")
                    output.append(state.get_escape_code())
            i += 1
            
    return "".join(output)


# =============================================================================
# FUNCTION: ANSI -> IRC
# =============================================================================

def ansi2irc(text: str, tolerance: int = 16, use_cache: bool = True) -> str:
    """
    Converts an ANSI SGR string to IRC codes.
    
    Args:
        text: The input string with ANSI codes.
        tolerance: Grayscale matching tolerance (default 16).
        use_cache: Whether to use/write lookup tables to disk (default True).
    """
    ansi_to_irc_map = _get_ansi2irc_map(tolerance, use_cache)
    out: List[str] = []

    # State tracking
    fg: Optional[int] = None
    bg: Optional[int] = None
    bold = False
    under = False
    reverse = False
    italic = False

    def emit_color() -> None:
        if fg is None and bg is None:
            out.append(IRC_COLOR)
            return
        if fg is not None and bg is not None:
            out.append(f"{IRC_COLOR}{fg:02d},{bg:02d}")
        elif fg is not None:
            out.append(f"{IRC_COLOR}{fg:02d}")
        elif bg is not None:
            # IRC has no set-bg-only command, use 99 or 00 for fg? 
            # Standard workaround: keep previous FG or use 00. 
            # We use 00 (white) as placeholder if FG unknown, or just format 00,bg
            out.append(f"{IRC_COLOR}00,{bg:02d}")

    pos = 0
    for m in SGR_RE.finditer(text):
        if m.start() > pos:
            out.append(text[pos:m.start()])

        params = m.group(1)
        if params == "" or params == "0":
            fg = bg = None
            bold = under = reverse = italic = False
            out.append(IRC_RESET)
            pos = m.end()
            continue

        parts = [p for p in params.split(";") if p != ""]
        i = 0
        changed_color = False
        new_fg, new_bg = fg, bg

        while i < len(parts):
            p = parts[i]
            if p == "1":
                if not bold: out.append(IRC_BOLD); bold = True
                i += 1
            elif p == "22":
                if bold: out.append(IRC_BOLD); bold = False
                i += 1
            elif p == "3":
                if not italic: out.append(IRC_ITALIC); italic = True
                i += 1
            elif p == "23":
                if italic: out.append(IRC_ITALIC); italic = False
                i += 1
            elif p == "4":
                if not under: out.append(IRC_UNDERLINE); under = True
                i += 1
            elif p == "24":
                if under: out.append(IRC_UNDERLINE); under = False
                i += 1
            elif p == "7":
                if not reverse: out.append(IRC_REVERSE); reverse = True
                i += 1
            elif p == "27":
                if reverse: out.append(IRC_REVERSE); reverse = False
                i += 1
            elif p in ("38", "48"):
                is_fg = (p == "38")
                i += 1
                if i < len(parts) and parts[i] in ("2", "5"):
                    mode = parts[i]
                    i += 1
                    irc_code = 0
                    if mode == "5": # 256 color
                        if i < len(parts):
                            try: idx = int(parts[i])
                            except ValueError: idx = 0
                            i += 1
                        else: idx = 0
                        irc_code = ansi_to_irc_map[idx] if 0 <= idx < len(ansi_to_irc_map) else 0
                    elif mode == "2": # TrueColor
                        if i + 2 < len(parts):
                            try: r=int(parts[i]); g=int(parts[i+1]); b=int(parts[i+2])
                            except ValueError: r=g=b=0
                            i += 3
                            rgb = (r << 16) | (g << 8) | b
                            irc_code = _rgb_to_irc_code(rgb, tolerance)
                        else: pass
                    
                    if is_fg: new_fg = irc_code
                    else: new_bg = irc_code
                    changed_color = True
                else: pass
            else: i += 1

        if changed_color:
            fg, bg = new_fg, new_bg
            emit_color()

        pos = m.end()

    if pos < len(text):
        out.append(text[pos:])

    out.append(IRC_RESET)
    return "".join(out)