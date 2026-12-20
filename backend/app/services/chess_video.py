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
from . import subtitles
from . import ffmpeg_utils as ff
from .text_utils import clamp, fingerprint

log = get_logger("chess_video")

W, H, FPS = 1080, 1920, 30
SQ = 120
BX, BY = 60, 520                      # board top-left (board is 960x960)
INTRO_S, OUTRO_S, PUZZLE_S = 2.4, 3.6, 3.2
TARGET_MOVES_S = 24.0                 # time given to the moves of the game
MAX_SHOWN_PLIES = 56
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


EVENT_WORDS = {
    "uz": [("world championship", "Jahon chempionati"), ("world cup", "Jahon kubogi"), ("world rapid", "Jahon rapid"),
           ("world blitz", "Jahon blits"), ("candidates", "Nomzodlar"), ("grand prix", "Gran-pri"),
           ("grand swiss", "Gran Shveysar"), ("olympiad", "Olimpiada"), ("championship", "chempionat"),
           ("tournament", "turnir"), ("quarterfinals", "chorak final"), ("quarterfinal", "chorak final"),
           ("semifinals", "yarim final"), ("semifinal", "yarim final"), ("finals", "final"), ("final", "final"),
           ("women's", "ayollar"), ("women", "ayollar"), ("open", "ochiq"), ("masters", "Masters"), ("blitz", "blits"),
           ("classical", "klassik"), ("round", "tur"), ("game", "o'yin"), ("chess", "shaxmat"), ("cup", "kubogi"),
           ("team", "jamoa")],
    "ru": [("world championship", "Чемпионат мира"), ("world cup", "Кубок мира"), ("candidates", "Претенденты"),
           ("grand prix", "Гран-при"), ("grand swiss", "Гран-швейцарка"), ("olympiad", "Олимпиада"),
           ("championship", "чемпионат"), ("tournament", "турнир"), ("quarterfinal", "четвертьфинал"),
           ("semifinal", "полуфинал"), ("final", "финал"), ("women's", "женский"), ("women", "женский"),
           ("open", "открытый"), ("blitz", "блиц"), ("rapid", "рапид"), ("classical", "классика"), ("round", "тур"),
           ("game", "партия"), ("chess", "шахматы"), ("cup", "кубок"), ("team", "командный")],
}
DEFAULT_TITLE = {"en": "CHESS", "ru": "ШАХМАТЫ", "uz": "SHAXMAT"}


def event_title(event: str, lang: str) -> str:
    """Tournament name for the top of the video, in the channel language (known words translated, names kept)."""
    ev = (event or "").strip()
    if not ev:
        return DEFAULT_TITLE.get(lang, "CHESS")
    for en, tr in EVENT_WORDS.get(lang, []):
        ev = re.sub(rf"\b{re.escape(en)}\b", tr, ev, flags=re.IGNORECASE)
    return ev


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


def _age_days(g) -> int:
    import datetime as _dt
    try:
        y, m, d = (int(x) if x.isdigit() else 1 for x in g.headers.get("UTCDate", g.headers.get("Date", "")).split("."))
        return max(0, (_dt.date.today() - _dt.date(y, m, d)).days)
    except Exception:
        return 365


def _score(g) -> float:
    n = _plies(g)
    bonus = 60 if g.headers.get("Result") != "1/2-1/2" else 0
    bonus += 80 if n <= 80 else 0
    try:
        bonus += 60 if g.end().board().is_checkmate() else 0   # a mate allows the "find the mate" puzzle
    except Exception:
        pass
    age = _age_days(g)   # the latest games of a running tournament (e.g. a world-championship match) go first
    fresh = 1000 if age <= 3 else 600 if age <= 10 else 250 if age <= 30 else 0
    return _avg_elo(g) + bonus + fresh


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
            for it in items[:20]:   # live rounds first, then past ones
                rid = (it.get("round") or {}).get("id")
                if rid:
                    round_ids.append(rid)
        except Exception as e:
            log.warning("broadcast list unreadable: %s", e)
    for rid in round_ids:
        pgn = _get(f"https://lichess.org/api/broadcast/round/{rid}.pgn", "application/x-chess-pgn", 40)
        if pgn:
            out += [g for g in _read_games(pgn) if _usable(g)]
        if len([g for g in out if _avg_elo(g) >= MIN_AVG_ELO]) >= 30:
            break
    if not [g for g in out if _avg_elo(g) >= MIN_AVG_ELO]:
        for user in TOP_PLAYERS[:3]:
            pgn = _get(f"https://lichess.org/api/games/user/{user}?max=8&finished=true&moves=true&tags=true&clocks=true&evals=true"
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

    exp = chess.pgn.StringExporter(headers=False, variations=False, comments=True)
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
    for node in game.mainline():
        mv = node.move
        fen = board.fen()
        clock = node.clock()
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
                    "promo": mv.promotion is not None, "board": board_map, "fen": fen,
                    "clock": int(clock) if clock is not None else None})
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
    try:  # engine review: evaluation, move labels (brilliant / mistake / blunder ...) and short explanations
        from . import chess_analysis

        analysis = chess_analysis.analyze(p["pgn"])
        if analysis and len(analysis) == len(plies):
            script["chess"]["analysis"] = analysis
            script["chess"]["notes"] = chess_analysis.explain(plies, analysis, L, [pl["fen"] for pl in plies])
        else:
            log_event("scriptwriter", "chess review unavailable (no Stockfish and no evaluations in the game)",
                      level="WARNING", video_id=video.id)
    except Exception as e:
        log_event("scriptwriter", f"chess review failed: {e}", level="WARNING", video_id=video.id)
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


# Piece silhouettes in a 100x100 box centred on (0, 0); drawn with outline so both colours read clearly.
_BASE = ("rect", -32, 28, 32, 40)
SHAPES = {
    "p": [("circle", 0, -20, 13), ("poly", [(-9, -9), (9, -9), (16, 28), (-16, 28)]), ("rect", -20, 24, 20, 30), _BASE],
    "r": [("poly", [(-26, -40), (-14, -40), (-14, -30), (-5, -30), (-5, -40), (5, -40), (5, -30), (14, -30), (14, -40),
                    (26, -40), (26, -22), (18, -14), (18, 22), (26, 28), (-26, 28), (-18, 22), (-18, -14), (-26, -22)]),
          _BASE],
    "n": [("poly", [(-28, 30), (-22, 6), (-6, -8), (-32, -14), (-26, -28), (-6, -40), (4, -46), (10, -36), (26, -16),
                    (30, 30)]), ("circle", -4, -26, 3.5), _BASE],
    "b": [("circle", 0, -42, 6), ("ellipse", -15, -36, 15, 12), ("poly", [(-13, 8), (13, 8), (20, 28), (-20, 28)]),
          ("rect", -18, 24, 18, 30), _BASE],
    "q": [("poly", [(-30, -26), (-18, 4), (-14, -30), (-6, 2), (0, -38), (6, 2), (14, -30), (18, 4), (30, -26), (22, 28),
                    (-22, 28)]), ("circle", -30, -30, 5), ("circle", -14, -34, 5), ("circle", 0, -42, 5),
          ("circle", 14, -34, 5), ("circle", 30, -30, 5), _BASE],
    "k": [("rect", -4, -46, 4, -24), ("rect", -12, -38, 12, -31), ("poly", [(-14, -22), (14, -22), (26, -6), (20, 28),
                                                                         (-20, 28), (-26, -6)]), _BASE],
}
PIECE_SCALE = 1.05


ASSETS = Path(__file__).resolve().parent.parent / "assets" / "chess"
_piece_imgs: dict[str, Any] = {}
PIECE_PX = 134   # the classic set (Cburnett) filled to the square, like on Lichess / chess.com


def _piece_img(sym: str):
    from PIL import Image

    key = ("w" if sym.isupper() else "b") + sym.upper()
    if key not in _piece_imgs:
        f = ASSETS / f"{key}.png"
        _piece_imgs[key] = Image.open(f).convert("RGBA").resize((PIECE_PX, PIECE_PX), Image.LANCZOS) if f.exists() else None
    return _piece_imgs[key]


def _draw_piece(target, sym: str, cx: float, cy: float):
    """Paste a piece picture centred on (cx, cy); `target` is a PIL image. Falls back to drawn silhouettes."""
    im = _piece_img(sym)
    if im is not None:
        target.paste(im, (int(cx - PIECE_PX / 2), int(cy - PIECE_PX / 2)), im)
        return
    from PIL import ImageDraw

    _draw_vector_piece(ImageDraw.Draw(target), sym, cx, cy)


def _draw_vector_piece(d, sym: str, cx: float, cy: float):
    white = sym.isupper()
    fill, edge = ((252, 252, 252), (25, 25, 30)) if white else ((38, 38, 46), (240, 240, 240))
    k = PIECE_SCALE
    ew = 4 if white else 3
    for part in SHAPES[sym.lower()]:
        kind = part[0]
        if kind == "poly":
            pts = [(cx + x * k, cy + y * k) for x, y in part[1]]
            d.polygon(pts, fill=fill)
            d.line(pts + [pts[0]], fill=edge, width=ew, joint="curve")
        elif kind == "rect":
            box = [cx + part[1] * k, cy + part[2] * k, cx + part[3] * k, cy + part[4] * k]
            d.rectangle(box, fill=fill, outline=edge, width=ew - 1)
        elif kind == "circle":
            x, y, r = part[1], part[2], part[3]
            if r < 4:   # the knight's eye: opposite colour
                d.ellipse([cx + (x - r) * k, cy + (y - r) * k, cx + (x + r) * k, cy + (y + r) * k], fill=edge)
            else:
                d.ellipse([cx + (x - r) * k, cy + (y - r) * k, cx + (x + r) * k, cy + (y + r) * k], fill=fill,
                          outline=edge, width=ew - 1)
        elif kind == "ellipse":
            x, y, rx, ry = part[1], part[2], part[3], part[4]
            d.ellipse([cx + (x - rx) * k, cy + (y - ry) * k, cx + (x + rx) * k, cy + (y + ry) * k], fill=fill,
                      outline=edge, width=ew - 1)


from .chess_analysis import LABEL_TEXT as LABEL_TEXT_ALL  # noqa: E402


LABEL_COLOR = {"brilliant": (27, 172, 166), "great": (92, 139, 176), "inaccuracy": (247, 199, 34),
               "mistake": (255, 164, 89), "blunder": (202, 52, 49), "mate": (130, 200, 90)}
LABEL_SYMBOL = {"brilliant": "!!", "great": "!", "inaccuracy": "?!", "mistake": "?", "blunder": "??", "mate": "#"}


def board_image(pieces: dict[int, str], last: Optional[tuple[int, int]] = None, skip: Optional[set[int]] = None,
                arrow: bool = True, check_sq: Optional[int] = None, badge: Optional[tuple[int, str]] = None,
                marks: Optional[dict[int, str]] = None):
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
        _draw_piece(img, sym, x + SQ / 2, y + SQ / 2)
    for sq, kind in (marks or {}).items():  # game result icons on the kings: crown = win, X = loss, = draw
        x, y = _sq_xy(sq)
        _result_icon(d, min(x + SQ - 12, SQ * 8 - 35), y + 14 if y + 14 > 35 else 35, kind)
    if badge and badge[1] in LABEL_SYMBOL:  # move quality mark (round, with shadow) on the corner of the destination square
        x, y = _sq_xy(badge[0])
        r = 31
        bx, by = min(x + SQ - 12, SQ * 8 - r - 4), max(y + 12, r + 4) if y + 12 < r + 4 else y + 12
        d.ellipse([bx - r + 2, by - r + 5, bx + r + 2, by + r + 5], fill=(0, 0, 0, 110))
        d.ellipse([bx - r, by - r, bx + r, by + r], fill=LABEL_COLOR[badge[1]] + (255,))
        sym = LABEL_SYMBOL[badge[1]]
        _text(d, (bx, by + 1), sym, 40 if len(sym) < 2 else 36, (255, 255, 255), stroke=1)
    return img


def _result_icon(d, cx: float, cy: float, kind: str) -> None:
    r = 31
    col = {"win": (219, 172, 20), "loss": (202, 52, 49), "draw": (150, 125, 100)}[kind]
    d.ellipse([cx - r + 2, cy - r + 5, cx + r + 2, cy + r + 5], fill=(0, 0, 0, 110))
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=col + (255,))
    white = (255, 255, 255, 255)
    if kind == "win":   # crown
        pts = [(-16, 11), (-18, -11), (-8, -1), (0, -15), (8, -1), (18, -11), (16, 11)]
        d.polygon([(cx + x, cy + y) for x, y in pts], fill=white)
        d.rectangle([cx - 16, cy + 12, cx + 16, cy + 17], fill=white)
    elif kind == "loss":   # white flag
        d.line([cx - 11, cy - 17, cx - 11, cy + 18], fill=white, width=5)
        d.polygon([(cx - 9, cy - 16), (cx + 17, cy - 10), (cx + 7, cy - 1), (cx + 17, cy + 7), (cx - 9, cy + 8)], fill=white)
    else:   # half a point
        _text(d, (cx, cy + 1), "\u00bd", 44, (255, 255, 255), stroke=1)


def result_marks(board: dict[int, str], result: str) -> dict[int, str]:
    """Crown on the winner's king, flag on the loser's king, '=' on both kings after a draw."""
    wk = next((sq for sq, s in board.items() if s == "K"), None)
    bk = next((sq for sq, s in board.items() if s == "k"), None)
    if result == "1-0":
        kinds = {wk: "win", bk: "loss"}
    elif result == "0-1":
        kinds = {wk: "loss", bk: "win"}
    elif result == "1/2-1/2":
        kinds = {wk: "draw", bk: "draw"}
    else:
        return {}
    return {sq: k for sq, k in kinds.items() if sq is not None}


def _fmt_clock(sec: Optional[int]) -> str:
    if sec is None:
        return ""
    h, rem = divmod(max(0, int(sec)), 3600)
    m, s_ = divmod(rem, 60)
    return f"{h}:{m:02d}:{s_:02d}" if h else f"{m}:{s_:02d}"


def _eval_bar(d, cp: Optional[float]) -> None:
    """Thin advantage bar left of the board: white share grows from the bottom."""
    from .chess_analysis import win_pct

    share = 0.5 if cp is None else win_pct(cp) / 100
    x0, x1, y0, y1 = 16, 44, BY, BY + 960
    d.rounded_rectangle([x0, y0, x1, y1], 8, fill=(30, 30, 36, 255), outline=(255, 255, 255, 90), width=2)
    top = y1 - int((y1 - y0) * share)
    d.rounded_rectangle([x0, top, x1, y1], 8, fill=(245, 245, 245, 255))
    d.line([x0, (y0 + y1) // 2, x1, (y0 + y1) // 2], fill=(255, 140, 0, 200), width=2)


def _card(d, y: int, name: str, elo: int, white: bool, active: bool, lang: str, clock: Optional[int] = None):
    t = TEXT[lang]
    d.rounded_rectangle([BX, y, BX + 960, y + 130], 26, fill=(255, 255, 255, 38 if active else 18),
                        outline=(255, 255, 255, 120) if active else None, width=3)
    d.ellipse([BX + 28, y + 36, BX + 86, y + 94], fill=(250, 250, 250) if white else (20, 20, 24), outline=(200, 200, 200), width=3)
    size = _fit(d, name, 52, 520 if clock is not None else 640)
    _text(d, (BX + 112, y + 52), name, size, anchor="lm")
    sub = t["white"] if white else t["black"]
    if elo:
        sub += f"  \u2022  {elo}"
    _text(d, (BX + 112, y + 100), sub, 28, (170, 190, 230), anchor="lm")
    if clock is not None:   # chess clock of this player
        low = clock < 30
        d.rounded_rectangle([BX + 690, y + 22, BX + 940, y + 108], 16, fill=(235, 235, 235, 255) if active else (60, 62, 74, 255))
        _text(d, (BX + 815, y + 66), _fmt_clock(clock), 54, (200, 30, 30) if low and active else ((20, 20, 24) if active else (225, 225, 225)))


def _wrap(d, text: str, size: int, max_w: int, lines: int = 2) -> list[str]:
    words, out, cur = text.split(), [], ""
    for w in words:
        trial = (cur + " " + w).strip()
        if d.textlength(trial, font=_font(size)) <= max_w or not cur:
            cur = trial
        else:
            out.append(cur)
            cur = w
    if cur:
        out.append(cur)
    return out[:lines]


_PROMO: list = [""]   # our site, an animated mark burned in at encode time (set by render() from the settings)


def _chrome(info: dict, lang: str, caption: str = "", sub: str = "", turn_white: Optional[bool] = None,
            header: Optional[str] = None, bg=None, clocks: Optional[dict] = None, label: str = "", note: str = "",
            cp: Optional[float] = None, show_eval: bool = False):
    from PIL import Image, ImageDraw

    img = (bg or _bg()).copy()
    d = ImageDraw.Draw(img, "RGBA")
    title = header if header is not None else event_title(info.get("event") or "", lang)
    _text(d, (W // 2, 120), title.upper()[:34], _fit(d, title.upper()[:34], 52, 940), (255, 200, 80))
    if info.get("round"):
        _text(d, (W // 2, 190), {"ru": f"ТУР {info['round']}", "uz": f"{info['round']}-TUR"}.get(lang, f"ROUND {info['round']}"), 36, (170, 190, 230))
    clocks = clocks or {}
    _card(d, 330, info["black"], info.get("black_elo", 0), False, turn_white is False, lang, clocks.get(False))
    _card(d, 1500, info["white"], info.get("white_elo", 0), True, turn_white is True, lang, clocks.get(True))
    if show_eval:
        _eval_bar(d, cp)
    y = 1700
    if caption:
        _text(d, (W // 2, y), caption, _fit(d, caption, 72, 960), (255, 255, 255), stroke=3)
        y += 64
    if label:  # move verdict, in its colour
        col = LABEL_COLOR.get(label, (255, 210, 120))
        txt = (sub or "")
        _text(d, (W // 2, y), txt, _fit(d, txt, 56, 960), col, stroke=3)
        y += 56
    elif sub:
        _text(d, (W // 2, y), sub, _fit(d, sub, 40, 960), (255, 210, 120))
        y += 48
    if note:
        for line in _wrap(d, note, 38, 940, 2):
            _text(d, (W // 2, y + 8), line, 38, (235, 240, 255), stroke=2)
            y += 46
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
        self.analysis = payload.get("analysis") or []
        if len(self.analysis) != len(plies):
            self.analysis = []
        self.notes = payload.get("notes") or {}
        self.clocks0: dict[bool, Optional[int]] = {True: None, False: None}
        for pl in plies[:self.skipped]:
            if pl["clock"] is not None:
                self.clocks0[pl["white"]] = pl["clock"]
        self.per = min(0.7, max(0.3, TARGET_MOVES_S / len(self.shown)))
        self.puzzle = bool(self.shown[-1]["mate"]) and len(self.shown) >= 2
        self.knocks: list[float] = []
        self.thumb: Optional[bytes] = None
        self._thumb_key = False
        self._timeline()

    def info_at(self, i: int) -> tuple[str, str, float]:
        """(label, note, cp white pov) for the i-th shown ply."""
        g = self.skipped + i
        if not self.analysis:
            return "", "", None
        a = self.analysis[g]
        return a["label"], self.notes.get(str(g), ""), a["cp"]

    def dur(self, i: int) -> float:
        """Seconds a move stays on screen: key moves are held long enough to read the explanation."""
        label, note, _ = self.info_at(i)
        extra = 2.0 if note else (0.6 if label in ("inaccuracy", "great", "brilliant", "mistake", "blunder") else 0.0)
        return self.per + extra

    def _timeline(self) -> None:
        t = INTRO_S
        for i, pl in enumerate(self.shown):
            if self.puzzle and i == len(self.shown) - 1:
                t += PUZZLE_S
            self.knocks.append(round(t + SLIDE_FRAMES / FPS, 2))
            t += self.dur(i)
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
        d.rounded_rectangle([140, 1760, 940, 1815], 20, fill=(220, 20, 60, 235))
        _text(d, (W // 2, 1788), text, 38)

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
        clocks = dict(self.clocks0)
        prev_cp: Optional[float] = None if not self.analysis else (
            self.analysis[self.skipped - 1]["cp"] if self.skipped else 0.2 * 100)
        for i, pl in enumerate(self.shown):
            if self.puzzle and i == n - 1:
                yield from self._puzzle_gen(prev, last, pl, dict(clocks))
            cap, sub = _ply_caption(pl, self.lang)
            label, note, cp = self.info_at(i)
            if pl["clock"] is not None:
                clocks[pl["white"]] = pl["clock"]
            show_eval = bool(self.analysis)
            if label in LABEL_TEXT_ALL[self.lang] and label != "mate":
                sub = f"{LABEL_SYMBOL[label]}  {LABEL_TEXT_ALL[self.lang][label]}"
            else:
                label = "mate" if label == "mate" else ""
            chrome_move = _chrome(info, self.lang, cap, "", turn_white=pl["white"], clocks=dict(clocks), cp=prev_cp,
                                  show_eval=show_eval)
            chrome = _chrome(info, self.lang, cap, sub, turn_white=pl["white"], clocks=dict(clocks), label=label,
                             note=note, cp=cp, show_eval=show_eval)
            frames_total = max(SLIDE_FRAMES + 2, round(self.dur(i) * FPS))
            # slide
            mover = pl["piece"]
            base_board = board_image(prev, last, skip={pl["from"]}, arrow=False)
            fx, fy = _sq_xy(pl["from"])
            tx, ty = _sq_xy(pl["to"])
            for k in range(1, SLIDE_FRAMES + 1):
                e = _ease(k / SLIDE_FRAMES)
                b = base_board.copy()
                _draw_piece(b, mover, fx + (tx - fx) * e + SQ / 2, fy + (ty - fy) * e + SQ / 2)
                yield _pil_bytes(self._with_board(chrome_move, b))
            ksq = _king_square(pl["board"], not pl["white"]) if (pl["check"] or pl["mate"]) else None
            marks = result_marks(pl["board"], self.p.get("result", "*")) if i == n - 1 else None
            final = self._with_board(chrome, board_image(pl["board"], (pl["from"], pl["to"]), check_sq=ksq,
                                                          badge=(pl["to"], label) if label else None, marks=marks))
            key = label in ("brilliant", "blunder", "great") and i >= max(2, n // 4)
            if (self.thumb is None and i >= mid) or (key and not self._thumb_key):
                self._thumb_key = key
                buf = io.BytesIO()
                final.save(buf, "JPEG", quality=88)
                self.thumb = buf.getvalue()
            hold_frames = frames_total - SLIDE_FRAMES
            raw = _pil_bytes(final)
            for _ in range(hold_frames):
                yield raw
            prev, last, prev_cp = pl["board"], (pl["from"], pl["to"]), cp
        # ---- outro
        yield from self._outro(prev, last)

    def _intro(self):
        t = TEXT[self.lang]
        from PIL import ImageDraw

        info = self.p
        img = _chrome(info, self.lang, "", "", header=event_title(info.get("event") or "", self.lang))
        d = ImageDraw.Draw(img, "RGBA")
        board = board_image(self.before, None, arrow=False)
        img.paste(board, (BX, BY))
        d.rectangle([0, BY, W, BY + 960], fill=(0, 0, 0, 80))
        d.rectangle([0, BY + 190, W, BY + 770], fill=(0, 0, 0, 200))
        _text(d, (W // 2, BY + 330), info["white"].upper(), _fit(d, info["white"].upper(), 84, 940), (255, 255, 255), stroke=4)
        _text(d, (W // 2, BY + 480), t["vs"].upper(), 60, (255, 200, 80), stroke=3)
        _text(d, (W // 2, BY + 630), info["black"].upper(), _fit(d, info["black"].upper(), 84, 940), (255, 255, 255), stroke=4)
        if self.skipped:
            _text(d, (W // 2, 1730), t["key"], 64, (255, 255, 255), stroke=3)
        return img

    def _puzzle_gen(self, prev, last, pl, clocks=None) -> Iterator[bytes]:
        """Position before the mating move: "find the mate" with a 3-2-1 countdown."""
        from PIL import ImageDraw

        t = TEXT[self.lang]
        turn = t["to_move"] if pl["white"] else t["black_to_move"]
        chrome = _chrome(self.p, self.lang, t["find"], turn, turn_white=pl["white"], clocks=clocks)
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
        img = _chrome(self.p, self.lang, "", "", header=event_title(self.p.get("event") or "", self.lang))
        d = ImageDraw.Draw(img, "RGBA")
        img.paste(board_image(prev, last, arrow=False, marks=result_marks(prev, res)), (BX, BY))
        d.rectangle([0, BY, W, BY + 960], fill=(0, 0, 0, 120))
        _text(d, (W // 2, BY + 300), score, 170, (255, 255, 255), stroke=5)
        _text(d, (W // 2, BY + 470), result_phrase(res, self.lang), 72, (255, 200, 80), stroke=3)
        _text(d, (W // 2, BY + 660), t["ask"], _fit(d, t["ask"], 50, 900), (255, 255, 255), stroke=3)
        if self.cta:
            self._banner(img, t["cta"])
        yield from self._hold(img, OUTRO_S)


# --------------------------------------------------------------------------- music
# (bpm, bass root Hz, arpeggio notes Hz): dark, driving tracks in the style of chess news Shorts. Synthesised here, so
# they are original and royalty-free; one is picked per video.
MUSIC_STYLES = [
    (132, 55.0, (220.0, 261.6, 329.6, 261.6)),     # A minor
    (120, 49.0, (196.0, 233.1, 293.7, 233.1)),     # G minor
    (140, 58.3, (233.1, 277.2, 349.2, 277.2)),     # Bb minor
    (126, 41.2, (164.8, 196.0, 246.9, 196.0)),     # E minor
]


def make_chess_music(dst: Path, duration: float, variant: int = 0) -> None:
    bpm, root, arp = MUSIC_STYLES[variant % len(MUSIC_STYLES)]
    B = 60.0 / bpm
    d = f"{duration + 1:.2f}"
    f0, f1, f2, f3 = arp
    n = f"mod(floor(t*2/{B:.5f}),4)"
    freq = f"if(eq({n},0),{f0},if(eq({n},1),{f1},if(eq({n},2),{f2},{f3})))"
    kick = f"0.9*sin(2*PI*{root * 1.0:.2f}*mod(t,{B:.5f})*(1+2.2*exp(-28*mod(t,{B:.5f}))))*exp(-7*mod(t,{B:.5f}))"
    hat = f"0.55*(random(0)*2-1)*exp(-55*mod(t+{B / 2:.5f},{B:.5f}))"
    bass = f"0.5*sin(2*PI*{root:.2f}*t)*(0.55+0.45*exp(-2.5*mod(t,{2 * B:.5f})))"
    arpe = (f"0.32*(sin(2*PI*({freq})*t)+0.35*sin(4*PI*({freq})*t))*exp(-5*mod(t,{B / 2:.5f}))"
            f"*(0.6+0.4*sin(2*PI*t/{8 * B:.4f}))")
    pad = f"0.16*(sin(2*PI*{f0 / 2:.2f}*t)+sin(2*PI*{f2 / 2:.2f}*t)+sin(2*PI*{f1 / 2:.2f}*t))"
    fade_out = max(0.0, duration - 1.6)
    ff.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"aevalsrc='{kick}':d={d}:s=44100",
            "-f", "lavfi", "-i", f"aevalsrc='{hat}':d={d}:s=44100",
            "-f", "lavfi", "-i", f"aevalsrc='{bass}':d={d}:s=44100",
            "-f", "lavfi", "-i", f"aevalsrc='{arpe}':d={d}:s=44100",
            "-f", "lavfi", "-i", f"aevalsrc='{pad}':d={d}:s=44100",
            "-filter_complex",
            "[1:a]highpass=f=6500[h];[2:a]lowpass=f=220[b];[3:a]lowpass=f=3200,aecho=0.7:0.5:180:0.28[a];"
            "[0:a][h][b][a][4:a]amix=inputs=5:normalize=0,acompressor=threshold=0.35:ratio=3,"
            f"afade=t=in:d=0.4,afade=t=out:st={fade_out:.2f}:d=1.6,alimiter=limit=0.92,"
            "aformat=sample_rates=44100:channel_layouts=stereo[m]",
            "-map", "[m]", "-t", f"{duration:.2f}", str(dst)], 120)


# --------------------------------------------------------------------------- audio + encode
def encode(plan: Plan, work: Path, out: Path, music_on: bool, music_volume: float, video_id: int, max_bytes: int) -> None:
    audio_inputs: list[Path] = []
    try:
        if music_on:
            m = work / "music.wav"
            make_chess_music(m, plan.total, video_id)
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
        chains.append(f"[{idx}:a]volume=0.85,afade=t=out:st={max(0.0, plan.total - 1.5):.2f}:d=1.5[m]")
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
    vmap = "0:v"
    if _PROMO[0]:
        pa = work / "promo.ass"
        pa.write_text(subtitles.promo_ass(_PROMO[0], plan.total, W, H), "utf-8")
        chains.append(f"[0:v]ass={ff._ass_filter_path(pa)}[v]")
        vmap = "[v]"
    cmd += ["-filter_complex", ";".join(chains), "-map", vmap, "-map", "[a]", "-c:v", "libx264", "-preset", "veryfast",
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


def video_promo(s) -> str:
    from .video_creator import promo_text

    return promo_text(s)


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
    _PROMO[0] = video_promo(s)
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
