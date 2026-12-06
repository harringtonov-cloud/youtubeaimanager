"""Chess Shorts: a real, recent game -> animated board video (no voice-over, no stock footage).

Format (modelled on news-style chess Shorts): player cards -> every move animated on a board with the last move
highlighted -> "find the mate" puzzle with a 3-2-1 countdown when the game ends in checkmate -> result card with a
question for the comments. Sound: music only (no voice, no effects). Games come from Lichess (live tournament broadcasts, then
top players' games); a few classic games are the offline fallback. Everything is drawn here with Pillow and piped to FFmpeg.
"""
from __future__ import annotations

import io
import json
import math
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Iterator, Optional

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import scope
from ..events import get_logger, log_event
from ..models import Idea, Video
from ..settings_store import get_settings
from ..stages import PermanentError, heartbeat
from ..storage import get_storage
from . import ffmpeg_utils as ff
from .text_utils import clamp, fingerprint

log = get_logger("chess_video")

W, H, FPS = 1080, 1920, 30
SQ = 120
BX, BY = 60, 520                      # board top-left (board is 960x960)
INTRO_S, OUTRO_S, PUZZLE_S = 2.4, 3.6, 3.2
TARGET_MOVES_S = 27.0                 # time given to the moves of the game
MAX_SHOWN_PLIES = 64
SLIDE_FRAMES = 6
LIGHT, DARK = (240, 217, 181), (181, 136, 99)
FONTS = ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
         "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"]
PIECE_FONTS = ["/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"]
GLYPH = {"k": "♚", "q": "♛", "r": "♜", "b": "♝", "n": "♞", "p": "♟"}
PIECE_NAME = {
    "en": {"k": "king", "q": "queen", "r": "rook", "b": "bishop", "n": "knight", "p": "pawn"},
    "ru": {"k": "король", "q": "ферзь", "r": "ладья", "b": "слон", "n": "конь", "p": "пешка"},
}
TEXT = {
    "en": {"white": "WHITE", "black": "BLACK", "to_move": "White to move" , "find": "FIND THE MATE IN 1", "mate": "CHECKMATE",
           "check": "Check", "castle": "Castles", "promo": "Promotion", "takes": "takes", "draw": "DRAW",
           "white_wins": "WHITE WINS", "black_wins": "BLACK WINS", "ask": "Who played better? Tell us below",
           "cta": "LIKE AND SUBSCRIBE", "moves": "moves", "vs": "vs", "key": "Key moments", "black_to_move": "Black to move"},
    "ru": {"white": "БЕЛЫЕ", "black": "ЧЁРНЫЕ", "to_move": "Ход белых", "find": "НАЙДИ МАТ В ОДИН ХОД", "mate": "МАТ",
           "check": "Шах", "castle": "Рокировка", "promo": "Превращение", "takes": "берёт", "draw": "НИЧЬЯ",
           "white_wins": "ПОБЕДА БЕЛЫХ", "black_wins": "ПОБЕДА ЧЁРНЫХ", "ask": "Кто сыграл лучше? Пишите в комментариях",
           "cta": "ЛАЙК  •  ПОДПИШИСЬ", "moves": "ходов", "vs": "против", "key": "Ключевые моменты", "black_to_move": "Ход чёрных"},
}


TEXT["uz"] = {"white": "OQ", "black": "QORA", "to_move": "Oqlar yurishi", "find": "1 YURISHDA MOT TOPING", "mate": "MOT",
              "check": "Shoh", "castle": "Rokirovka", "promo": "Almashtirish", "takes": "oladi", "draw": "DURANG",
              "white_wins": "OQLAR YUTDI", "black_wins": "QORALAR YUTDI", "ask": "Kim yaxshi o'ynadi? Izohda yozing",
              "cta": "LAYK VA OBUNA", "moves": "yurish", "vs": "vs", "key": "Muhim lahzalar", "black_to_move": "Qoralar yurishi"}
PIECE_NAME["uz"] = {"k": "shoh", "q": "farzin", "r": "ruh", "b": "fil", "n": "ot", "p": "piyoda"}


def _lang(code: str) -> str:
    c = (code or "").lower()
    return "ru" if c.startswith("ru") else "uz" if c.startswith("uz") else "en"


# --------------------------------------------------------------------------- games
OPERA = ('[Event "Paris opera box"][Site "Paris"][Date "1858.??.??"][White "Paul Morphy"][Black "Duke of Brunswick and Count Isouard"]'
         '[Result "1-0"][WhiteElo "2690"][BlackElo "1800"]\n\n'
         "1. e4 e5 2. Nf3 d6 3. d4 Bg4 4. dxe5 Bxf3 5. Qxf3 dxe5 6. Bc4 Nf6 7. Qb3 Qe7 8. Nc3 c6 9. Bg5 b5 10. Nxb5 cxb5 "
         "11. Bxb5+ Nbd7 12. O-O-O Rd8 13. Rxd7 Rxd7 14. Rd1 Qe6 15. Bxd7+ Nxd7 16. Qb8+ Nxb8 17. Rd8# 1-0")
IMMORTAL = ('[Event "London"][Site "London"][Date "1851.06.21"][White "Adolf Anderssen"][Black "Lionel Kieseritzky"]'
            '[Result "1-0"]\n\n'
            "1. e4 e5 2. f4 exf4 3. Bc4 Qh4+ 4. Kf1 b5 5. Bxb5 Nf6 6. Nf3 Qh6 7. d3 Nh5 8. Nh4 Qg5 9. Nf5 c6 10. g4 Nf6 "
            "11. Rg1 cxb5 12. h4 Qg6 13. h5 Qg5 14. Qf3 Ng8 15. Bxf4 Qf6 16. Nc3 Bc5 17. Nd5 Qxb2 18. Bd6 Bxg1 19. e5 Qxa1+ "
            "20. Ke2 Na6 21. Nxg7+ Kd8 22. Qf6+ Nxf6 23. Be7# 1-0")
CLASSICS = [OPERA, IMMORTAL]
TOP_PLAYERS = ["DrNykterstein", "nihalsarin2004", "Alireza2003", "penguingim1", "GMWSO", "Fins"]
HEADERS = {"User-Agent": "youtube-ai-manager/1.0 (chess shorts)"}


def _get(url: str, accept: str = "*/*", timeout: float = 30.0) -> Optional[str]:
    try:
        r = httpx.get(url, headers={**HEADERS, "Accept": accept}, timeout=timeout, follow_redirects=True)
        if r.status_code == 200:
            return r.text
        log.warning("GET %s -> %s", url, r.status_code)
    except Exception as e:  # network trouble must never break planning
        log.warning("GET %s failed: %s", url, e)
    return None


def _read_games(pgn_text: str, limit: int = 60) -> list:
    import chess.pgn

    games = []
    stream = io.StringIO(pgn_text)
    while len(games) < limit:
        try:
            g = chess.pgn.read_game(stream)
        except Exception:
            break
        if g is None:
            break
        games.append(g)
    return games


def _elo(g, key: str) -> int:
    try:
        return int(g.headers.get(key, "0"))
    except ValueError:
        return 0


def _plies(g) -> int:
    return sum(1 for _ in g.mainline_moves())


def _usable(g) -> bool:
    return g.headers.get("Result") in ("1-0", "0-1", "1/2-1/2") and 24 <= _plies(g) <= 160 \
        and "?" not in g.headers.get("White", "?")[:1] and not g.headers.get("FEN")


MIN_AVG_ELO = 2550   # only games of strong players: the best of the recent and past tournaments


def _avg_elo(g) -> float:
    return (_elo(g, "WhiteElo") + _elo(g, "BlackElo")) / 2


def _score(g) -> float:
    n = _plies(g)
    bonus = 60 if g.headers.get("Result") != "1/2-1/2" else 0
    bonus += 80 if n <= 80 else 0
    try:
        bonus += 60 if g.end().board().is_checkmate() else 0   # a mate allows the "find the mate" puzzle
    except Exception:
        pass
    return _avg_elo(g) + bonus


def fetch_candidates() -> list:
    """Finished games, best first: live broadcasts of real tournaments, then strong players' recent games."""
    out: list = []
    top = _get("https://lichess.org/api/broadcast/top", "application/json")
    round_ids: list[str] = []
    if top:
        try:
            data = json.loads(top)
            items = list(data.get("active") or [])
            past = data.get("past")
            items += list(past.get("currentPageResults") or []) if isinstance(past, dict) else list(past or [])
            for it in items[:14]:   # live rounds first, then past ones
                rid = (it.get("round") or {}).get("id")
                if rid:
                    round_ids.append(rid)
        except Exception as e:
            log.warning("broadcast list unreadable: %s", e)
    for rid in round_ids:
        pgn = _get(f"https://lichess.org/api/broadcast/round/{rid}.pgn", "application/x-chess-pgn", 40)
        if pgn:
            out += [g for g in _read_games(pgn) if _usable(g)]
        if len([g for g in out if _avg_elo(g) >= MIN_AVG_ELO]) >= 12:
            break
    if not [g for g in out if _avg_elo(g) >= MIN_AVG_ELO]:
        for user in TOP_PLAYERS[:3]:
            pgn = _get(f"https://lichess.org/api/games/user/{user}?max=8&finished=true&moves=true&tags=true"
                       "&perfType=rapid,classical,blitz", "application/x-chess-pgn", 40)
            if pgn:
                out += [g for g in _read_games(pgn, 8) if _usable(g)]
            if len([g for g in out if _avg_elo(g) >= MIN_AVG_ELO]) >= 8:
                break
    out = [g for g in out if _avg_elo(g) >= MIN_AVG_ELO]   # fresh games first-class, past ones only if they are top quality
    out.sort(key=_score, reverse=True)
    return out


def classic_games() -> list:
    return [g for t in CLASSICS for g in _read_games(t, 1)]


def _nice(name: str) -> str:
    name = (name or "?").strip()
    if "," in name:
        last, first = [p.strip() for p in name.split(",", 1)]
        return f"{first} {last}".strip()
    return name


def _surname(name: str) -> str:
    n = _nice(name)
    return n.split()[-1] if n else n


def game_key(g) -> str:
    h = g.headers
    return "|".join([h.get("Site", ""), h.get("White", ""), h.get("Black", ""), h.get("Date", ""), h.get("Round", ""),
                     str(_plies(g))])


def game_to_payload(g) -> dict:
    import chess.pgn

    exp = chess.pgn.StringExporter(headers=False, variations=False, comments=False)
    moves = g.accept(exp)
    h = g.headers
    return {"pgn": moves, "white": _nice(h.get("White", "White")), "black": _nice(h.get("Black", "Black")),
            "white_elo": _elo(g, "WhiteElo"), "black_elo": _elo(g, "BlackElo"), "result": h.get("Result", "*"),
            "event": h.get("Event", "")[:60], "round": h.get("Round", ""), "date": h.get("Date", "")}


def result_phrase(res: str, lang: str) -> str:
    t = TEXT[_lang(lang)]
    return {"1-0": t["white_wins"], "0-1": t["black_wins"]}.get(res, t["draw"])


def make_ideas(db: Session, n: int = 2) -> int:
    """Create `n` ideas from fresh games (the game itself is stored in the idea: no network needed later)."""
    s = get_settings(db)
    known = {fp for (fp,) in db.execute(select(Idea.fingerprint)).all()}
    games = fetch_candidates()
    games += classic_games()
    created = 0
    for g in games:
        if created >= n:
            break
        key = game_key(g)
        fp = scope.salt_fingerprint(fingerprint("chess " + key))
        if fp in known:
            continue
        p = game_to_payload(g)
        plies = _plies(g)
        topic = clamp(f"{_surname(p['white'])} vs {_surname(p['black'])}: {result_phrase(p['result'], 'en').title()} "
                      f"in {(plies + 1) // 2} moves", 120)
        kws = ["chess", "chess game", _surname(p["white"]).lower(), _surname(p["black"]).lower(), "grandmaster"]
        if p["event"]:
            kws.append(p["event"].lower()[:40])
        db.add(Idea(topic=topic, angle=json.dumps(p), hook=p["event"], keywords=kws, category="chess", source="chess",
                    status="approved", score=95.0 + created, fingerprint=fp))
        try:
            db.commit()
        except Exception:
            db.rollback()
            continue
        known.add(fp)
        created += 1
    log_event("director", f"chess mode: {created} new game ideas ({len(games)} games found)")
    return created


# --------------------------------------------------------------------------- game -> plies
START_MAP = {}


def _start_map() -> dict[int, str]:
    import chess

    return {sq: p.symbol() for sq, p in chess.Board().piece_map().items()}


def build_plies(pgn_moves: str) -> list[dict]:
    """SAN movetext -> list of plies with everything the renderer needs. Raises ValueError on an illegal game."""
    import chess
    import chess.pgn

    game = chess.pgn.read_game(io.StringIO(pgn_moves))
    if game is None:
        raise ValueError("no game in PGN")
    board = game.board()
    out: list[dict] = []
    for mv in game.mainline_moves():
        san = board.san(mv)
        piece = board.piece_at(mv.from_square)
        captured = board.piece_at(mv.to_square)
        if board.is_en_passant(mv):
            captured = chess.Piece(chess.PAWN, not board.turn)
        castle = board.is_castling(mv)
        white = board.turn == chess.WHITE
        no = board.fullmove_number
        board.push(mv)
        board_map = {sq: p.symbol() for sq, p in board.piece_map().items()}
        out.append({"san": san, "from": mv.from_square, "to": mv.to_square, "piece": piece.symbol(),
                    "captured": captured.symbol() if captured else None, "white": white, "no": no,
                    "check": board.is_check(), "mate": board.is_checkmate(), "castle": castle,
                    "promo": mv.promotion is not None, "board": board_map})
    if not out:
        raise ValueError("empty game")
    return out


# --------------------------------------------------------------------------- script
def _summary(p: dict, plies: list[dict], lang: str) -> str:
    L = _lang(lang)
    n = (len(plies) + 1) // 2
    res = result_phrase(p["result"], lang).capitalize()
    ev = f" {p['event']}." if p.get("event") else ""
    if L == "uz":
        text = f"{p['white']} va {p['black']}.{ev} {res}, {n} yurish."
    elif L == "ru":
        text = f"{p['white']} против {p['black']}.{ev} {res}, {n} ходов."
    else:
        text = f"{p['white']} vs {p['black']}.{ev} {res} after {n} moves."
    if plies[-1]["mate"]:
        text += {"en": " Ends in checkmate.", "ru": " Партия закончилась матом.", "uz": " O'yin mot bilan tugadi."}[L]
    return text


def write_script(db: Session, video: Video) -> None:
    idea = video.idea
    if idea is None:
        raise PermanentError("chess video has no idea")
    try:
        p = json.loads(idea.angle)
        plies = build_plies(p["pgn"])
    except Exception as e:
        raise PermanentError(f"chess game is unreadable: {e}") from e
    s = get_settings(db)
    L = _lang(s.language)
    summary = _summary(p, plies, s.language)
    hook = f"{p['white']} {TEXT[L]['vs']} {p['black']}"
    script = {
        "kind": "chess", "title": idea.topic, "hook": hook, "closing": TEXT[L]["ask"],
        "scenes": [{"voiceover": summary, "visual_query": "chess board", "on_screen_text": "", "image_prompt": ""}],
        "voiceover": summary, "word_count": len(summary.split()), "language": s.language,
        "chess": {k: p[k] for k in ("pgn", "white", "black", "white_elo", "black_elo", "result", "event", "round", "date")},
    }
    video.script = script
    video.content_hash = fingerprint(p["pgn"])[:60]
    db.commit()
    log_event("scriptwriter", f"chess script ready ({len(plies)} plies)", video_id=video.id)


# --------------------------------------------------------------------------- drawing
_font_cache: dict[tuple[str, int], Any] = {}


def _font(size: int, pieces: bool = False):
    from PIL import ImageFont

    key = ("p" if pieces else "t", size)
    if key not in _font_cache:
        for path in (PIECE_FONTS if pieces else FONTS):
            if Path(path).exists():
                _font_cache[key] = ImageFont.truetype(path, size)
                break
        else:
            _font_cache[key] = ImageFont.load_default()
    return _font_cache[key]


def _background():
    from PIL import Image

    top, bottom = (14, 22, 48), (6, 8, 18)
    col = Image.linear_gradient("L").resize((W, H))
    img = Image.merge("RGB", [col.point(lambda v, a=a, b=b: int(a + (b - a) * v / 255)) for a, b in zip(top, bottom)])
    return img


def _text(d, xy, text: str, size: int, fill=(255, 255, 255), anchor="mm", stroke: int = 0):
    d.text(xy, text, font=_font(size), fill=fill, anchor=anchor, stroke_width=stroke, stroke_fill=(0, 0, 0))


def _fit(d, text: str, size: int, max_w: int) -> int:
    while size > 24 and d.textlength(text, font=_font(size)) > max_w:
        size -= 2
    return size


def _sq_xy(sq: int) -> tuple[int, int]:
    f, r = sq % 8, sq // 8
    return f * SQ, (7 - r) * SQ


def _draw_piece(d, sym: str, cx: float, cy: float):
    white = sym.isupper()
    g = GLYPH[sym.lower()]
    fill, edge = ((255, 255, 255), (30, 30, 30)) if white else ((24, 24, 28), (225, 225, 225))
    d.text((cx, cy + 4), g, font=_font(104, pieces=True), fill=fill, anchor="mm", stroke_width=3 if white else 2,
           stroke_fill=edge)


def board_image(pieces: dict[int, str], last: Optional[tuple[int, int]] = None, skip: Optional[set[int]] = None,
                arrow: bool = True, check_sq: Optional[int] = None):
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (SQ * 8, SQ * 8))
    d = ImageDraw.Draw(img, "RGBA")
    for sq in range(64):
        x, y = _sq_xy(sq)
        light = (sq % 8 + sq // 8) % 2 == 1
        d.rectangle([x, y, x + SQ, y + SQ], fill=LIGHT if light else DARK)
        if last and sq in last:
            d.rectangle([x, y, x + SQ, y + SQ], fill=(246, 220, 60, 120))
        if check_sq == sq:
            d.ellipse([x + 6, y + 6, x + SQ - 6, y + SQ - 6], fill=(230, 40, 40, 150))
    for i in range(8):  # coordinates
        d.text((i * SQ + 6, 8 * SQ - 6), "abcdefgh"[i], font=_font(22), fill=(60, 40, 30, 200), anchor="lb")
        d.text((SQ * 8 - 6, (7 - i) * SQ + 6), str(i + 1), font=_font(22), fill=(60, 40, 30, 200), anchor="rt")
    if last and arrow:
        (ax, ay), (bx, by) = _sq_xy(last[0]), _sq_xy(last[1])
        x1, y1, x2, y2 = ax + SQ / 2, ay + SQ / 2, bx + SQ / 2, by + SQ / 2
        L = math.hypot(x2 - x1, y2 - y1) or 1
        ux, uy = (x2 - x1) / L, (y2 - y1) / L
        sx, sy = x2 - ux * 36, y2 - uy * 36
        col = (255, 140, 0, 175)
        d.line([x1, y1, sx, sy], fill=col, width=16)
        nx, ny = -uy, ux
        d.polygon([(x2, y2), (sx + nx * 26, sy + ny * 26), (sx - nx * 26, sy - ny * 26)], fill=col)
    for sq, sym in pieces.items():
        if skip and sq in skip:
            continue
        x, y = _sq_xy(sq)
        _draw_piece(d, sym, x + SQ / 2, y + SQ / 2)
    return img


def _card(d, y: int, name: str, elo: int, white: bool, active: bool, lang: str):
    t = TEXT[lang]
    d.rounded_rectangle([BX, y, BX + 960, y + 130], 26, fill=(255, 255, 255, 38 if active else 18),
                        outline=(255, 255, 255, 120) if active else None, width=3)
    d.ellipse([BX + 28, y + 36, BX + 86, y + 94], fill=(250, 250, 250) if white else (20, 20, 24), outline=(200, 200, 200), width=3)
    size = _fit(d, name, 54, 640)
    _text(d, (BX + 112, y + 52), name, size, anchor="lm")
    _text(d, (BX + 112, y + 100), t["white"] if white else t["black"], 26, (170, 190, 230), anchor="lm")
    if elo:
        _text(d, (BX + 930, y + 65), str(elo), 48, (120, 220, 255), anchor="rm")


def _chrome(info: dict, lang: str, caption: str = "", sub: str = "", turn_white: Optional[bool] = None,
            header: Optional[str] = None, bg=None):
    from PIL import Image, ImageDraw

    img = (bg or _bg()).copy()
    d = ImageDraw.Draw(img, "RGBA")
    title = header if header is not None else (info.get("event") or "CHESS")
    _text(d, (W // 2, 120), title.upper()[:34], _fit(d, title.upper()[:34], 52, 940), (255, 200, 80))
    if info.get("round"):
        _text(d, (W // 2, 190), {"ru": f"ТУР {info['round']}", "uz": f"{info['round']}-TUR"}.get(lang, f"ROUND {info['round']}"), 36, (170, 190, 230))
    _card(d, 330, info["black"], info.get("black_elo", 0), False, turn_white is False, lang)
    _card(d, 1500, info["white"], info.get("white_elo", 0), True, turn_white is True, lang)
    if caption:
        _text(d, (W // 2, 1730), caption, _fit(d, caption, 78, 960), (255, 255, 255), stroke=3)
    if sub:
        _text(d, (W // 2, 1820), sub, _fit(d, sub, 40, 960), (255, 210, 120))
    return img


_BG: list = []


def _bg():
    if not _BG:
        _BG.append(_background())
    return _BG[0]


def _ply_caption(pl: dict, lang: str) -> tuple[str, str]:
    t = TEXT[lang]
    num = f"{pl['no']}." if pl["white"] else f"{pl['no']}..."
    cap = f"{num} {pl['san']}"
    names = PIECE_NAME[lang]
    sub = ""
    if pl["mate"]:
        sub = t["mate"]
    elif pl["promo"]:
        sub = t["promo"]
    elif pl["castle"]:
        sub = t["castle"]
    elif pl["captured"]:
        sub = f"{names[pl['piece'].lower()]} {t['takes']} {names[pl['captured'].lower()]}"
    elif pl["check"]:
        sub = t["check"]
    return cap, sub


def _king_square(pieces: dict[int, str], white: bool) -> Optional[int]:
    k = "K" if white else "k"
    return next((sq for sq, s in pieces.items() if s == k), None)


def _ease(x: float) -> float:
    return 1 - (1 - x) ** 3


def _pil_bytes(img) -> bytes:
    return img.convert("RGB").tobytes()


class Plan:
    """What the video shows, in order. `frames()` yields raw RGB frames; `knocks` are sound times in seconds."""

    def __init__(self, payload: dict, plies: list[dict], lang: str, cta: bool = True):
        self.p, self.lang, self.cta = payload, lang, cta
        self.start_map = _start_map()
        self.shown = plies
        self.before: dict[int, str] = dict(self.start_map)
        self.skipped = 0
        if len(plies) > MAX_SHOWN_PLIES:  # long game: jump straight to its last stretch
            self.skipped = len(plies) - MAX_SHOWN_PLIES
            self.before = dict(plies[self.skipped - 1]["board"])
            self.shown = plies[self.skipped:]
        self.per = min(0.7, max(0.3, TARGET_MOVES_S / len(self.shown)))
        self.puzzle = bool(self.shown[-1]["mate"]) and len(self.shown) >= 2
        self.knocks: list[float] = []
        self.thumb: Optional[bytes] = None
        self._timeline()

    def _timeline(self) -> None:
        t = INTRO_S
        for i, pl in enumerate(self.shown):
            if self.puzzle and i == len(self.shown) - 1:
                t += PUZZLE_S
            self.knocks.append(round(t + SLIDE_FRAMES / FPS, 2))
            t += self.per
        self.moves_end = t
        self.total = t + OUTRO_S

    def _hold(self, img, seconds: float) -> Iterator[bytes]:
        raw = _pil_bytes(img)
        for _ in range(max(1, round(seconds * FPS))):
            yield raw

    def _with_board(self, chrome, board):
        out = chrome.copy()
        out.paste(board, (BX, BY))
        return out

    def _banner(self, img, text: str):
        from PIL import ImageDraw

        d = ImageDraw.Draw(img, "RGBA")
        d.rounded_rectangle([140, 1850, 940, 1912], 20, fill=(220, 20, 60, 235))
        _text(d, (W // 2, 1881), text, 40)

    def frames(self) -> Iterator[bytes]:
        from PIL import ImageDraw

        info = self.p
        # ---- intro
        intro = self._intro()
        yield from self._hold(intro, INTRO_S)
        prev = self.before
        last: Optional[tuple[int, int]] = None
        n = len(self.shown)
        mid = max(0, int(n * 0.6))
        for i, pl in enumerate(self.shown):
            if self.puzzle and i == n - 1:
                yield from self._puzzle_gen(prev, last, pl)
            cap, sub = _ply_caption(pl, self.lang)
            chrome = _chrome(info, self.lang, cap, sub, turn_white=pl["white"])
            frames_total = max(SLIDE_FRAMES + 2, round(self.per * FPS))
            # slide
            mover = pl["piece"]
            base_board = board_image(prev, last, skip={pl["from"]}, arrow=False)
            fx, fy = _sq_xy(pl["from"])
            tx, ty = _sq_xy(pl["to"])
            for k in range(1, SLIDE_FRAMES + 1):
                e = _ease(k / SLIDE_FRAMES)
                b = base_board.copy()
                _draw_piece(ImageDraw.Draw(b), mover, fx + (tx - fx) * e + SQ / 2, fy + (ty - fy) * e + SQ / 2)
                yield _pil_bytes(self._with_board(chrome, b))
            ksq = _king_square(pl["board"], not pl["white"]) if (pl["check"] or pl["mate"]) else None
            final = self._with_board(chrome, board_image(pl["board"], (pl["from"], pl["to"]), check_sq=ksq))
            if self.thumb is None and i >= mid:
                buf = io.BytesIO()
                final.save(buf, "JPEG", quality=88)
                self.thumb = buf.getvalue()
            hold_frames = frames_total - SLIDE_FRAMES
            raw = _pil_bytes(final)
            for _ in range(hold_frames):
                yield raw
            prev, last = pl["board"], (pl["from"], pl["to"])
        # ---- outro
        yield from self._outro(prev, last)

    def _intro(self):
        t = TEXT[self.lang]
        from PIL import ImageDraw

        info = self.p
        img = _chrome(info, self.lang, "", "", header=info.get("event") or "CHESS")
        d = ImageDraw.Draw(img, "RGBA")
        board = board_image(self.before, None, arrow=False)
        img.paste(board, (BX, BY))
        d.rectangle([0, BY, W, BY + 960], fill=(0, 0, 0, 120))
        _text(d, (W // 2, BY + 330), info["white"].upper(), _fit(d, info["white"].upper(), 84, 940), (255, 255, 255), stroke=4)
        _text(d, (W // 2, BY + 480), t["vs"].upper(), 60, (255, 200, 80), stroke=3)
        _text(d, (W // 2, BY + 630), info["black"].upper(), _fit(d, info["black"].upper(), 84, 940), (255, 255, 255), stroke=4)
        if self.skipped:
            _text(d, (W // 2, 1730), t["key"], 64, (255, 255, 255), stroke=3)
        return img

    def _puzzle_gen(self, prev, last, pl) -> Iterator[bytes]:
        """Position before the mating move: "find the mate" with a 3-2-1 countdown."""
        from PIL import ImageDraw

        t = TEXT[self.lang]
        turn = t["to_move"] if pl["white"] else t["black_to_move"]
        chrome = _chrome(self.p, self.lang, t["find"], turn, turn_white=pl["white"])
        board = board_image(prev, last, arrow=False)
        base = self._with_board(chrome, board)
        steps = [("3", 1.0), ("2", 1.0), ("1", 1.0), ("", PUZZLE_S - 3.0)]
        for label, secs in steps:
            img = base.copy()
            if label:
                d = ImageDraw.Draw(img, "RGBA")
                d.ellipse([W // 2 - 90, BY + 480 - 90, W // 2 + 90, BY + 480 + 90], fill=(0, 0, 0, 170))
                _text(d, (W // 2, BY + 480), label, 120, (255, 200, 80), stroke=4)
            yield from self._hold(img, secs)

    def _outro(self, prev, last) -> Iterator[bytes]:
        from PIL import ImageDraw

        t = TEXT[self.lang]
        res = self.p.get("result", "*")
        score = {"1-0": "1 - 0", "0-1": "0 - 1"}.get(res, "\u00bd - \u00bd")
        img = _chrome(self.p, self.lang, "", "", header=self.p.get("event") or "CHESS")
        d = ImageDraw.Draw(img, "RGBA")
        img.paste(board_image(prev, last, arrow=False), (BX, BY))
        d.rectangle([0, BY, W, BY + 960], fill=(0, 0, 0, 150))
        _text(d, (W // 2, BY + 300), score, 170, (255, 255, 255), stroke=5)
        _text(d, (W // 2, BY + 470), result_phrase(res, self.lang), 72, (255, 200, 80), stroke=3)
        _text(d, (W // 2, BY + 660), t["ask"], _fit(d, t["ask"], 50, 900), (255, 255, 255), stroke=3)
        if self.cta:
            self._banner(img, t["cta"])
        yield from self._hold(img, OUTRO_S)


# --------------------------------------------------------------------------- audio + encode
def encode(plan: Plan, work: Path, out: Path, music_on: bool, music_volume: float, video_id: int, max_bytes: int) -> None:
    audio_inputs: list[Path] = []
    try:
        if music_on:
            m = work / "music.wav"
            ff.make_music(m, plan.total, video_id)
            audio_inputs.append(m)
    except Exception as e:
        log.warning("music skipped: %s", e)
    sfx = None  # no piece sounds and no voice: the video carries only music, like the reference Shorts
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}",
           "-r", str(FPS), "-i", "-"]
    chains, labels = [], []
    idx = 1
    if audio_inputs:
        cmd += ["-i", str(audio_inputs[0])]
        chains.append(f"[{idx}:a]volume={max(music_volume, 0.25):.3f},afade=t=out:st={max(0.0, plan.total - 1.5):.2f}:d=1.5[m]")
        labels.append("[m]")
        idx += 1
    if sfx:
        cmd += ["-i", str(sfx)]
        chains.append(f"[{idx}:a]volume=1.0[x]")
        labels.append("[x]")
        idx += 1
    if labels:
        chains.append(f"{''.join(labels)}amix=inputs={len(labels)}:normalize=0,aformat=channel_layouts=stereo[a]")
    else:
        cmd += ["-f", "lavfi", "-i", f"anullsrc=r=44100:cl=stereo"]
        chains.append(f"[{idx}:a]anull[a]")
    cmd += ["-filter_complex", ";".join(chains), "-map", "0:v", "-map", "[a]", "-c:v", "libx264", "-preset", "veryfast",
            "-crf", "23", *ff.rate_cap_args(plan.total, max_bytes), "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
            "-t", f"{plan.total:.3f}", "-movflags", "+faststart", str(out)]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        assert proc.stdin is not None
        for raw in plan.frames():
            proc.stdin.write(raw)
        proc.stdin.close()
        err = proc.stderr.read().decode(errors="replace") if proc.stderr else ""
        if proc.wait(timeout=600) != 0:
            raise ff.FFmpegError("ffmpeg failed: " + "\n".join(err.strip().splitlines()[-8:]))
    except BrokenPipeError as e:
        err = proc.stderr.read().decode(errors="replace") if proc.stderr else ""
        raise ff.FFmpegError("ffmpeg closed the pipe: " + "\n".join(err.strip().splitlines()[-8:])) from e
    finally:
        if proc.poll() is None:
            proc.kill()


MAX_FILE_BYTES = 44 * 1024 * 1024


def render(db: Session, video: Video) -> None:
    script = video.script or {}
    payload = script.get("chess")
    if not payload:
        raise PermanentError("chess script missing")
    s = get_settings(db)
    try:
        plies = build_plies(payload["pgn"])
    except Exception as e:
        raise PermanentError(f"chess game is unreadable: {e}") from e
    plan = Plan(payload, plies, _lang(s.language))
    if plan.total > 178:
        raise PermanentError(f"chess video would be {plan.total:.0f}s - too long for a Short")
    storage = get_storage()
    work = Path(tempfile.mkdtemp(prefix=f"yam-chess-{video.id}-"))
    try:
        out = work / "final.mp4"
        encode(plan, work, out, s.music_enabled, s.music_volume, video.id, MAX_FILE_BYTES)
        heartbeat(db, video)
        info = ff.probe(out)
        if not (info["has_video"] and info["has_audio"]) or (info["width"], info["height"]) != (W, H):
            raise RuntimeError(f"render verification failed: {info}")
        if out.stat().st_size > MAX_FILE_BYTES:
            raise RuntimeError("chess video is too big")
        if plan.thumb:
            fp = work / "frame.jpg"
            fp.write_bytes(plan.thumb)
            storage.put_file(fp, f"videos/{video.id}/frame.jpg", "image/jpeg")
        vkey = f"videos/{video.id}/video.mp4"
        storage.put_file(out, vkey, "video/mp4")
        video.video_key = vkey
        video.duration_seconds = round(info["duration"], 2)
        video.assets = {"clips": [], "tts": {}, "note": "Animated chess board drawn from a real game (Lichess PGN); no voice-over."}
        db.commit()
        log_event("video", f"rendered chess video {info['duration']:.1f}s ({len(plies)} plies)", video_id=video.id)
    finally:
        shutil.rmtree(work, ignore_errors=True)
