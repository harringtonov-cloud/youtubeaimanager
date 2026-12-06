"""Engine review of a chess game: evaluation after every move, move quality labels and short human explanations.

Needs a Stockfish binary (installed by the workflow / Dockerfile). Without it the game's own [%eval] comments are used
when present; with neither, the video simply shows no labels. Labels: brilliant (!!), great (!), inaccuracy (?!),
mistake (?), blunder (??), mate.
"""
from __future__ import annotations

import io
import json
import math
import os
import shutil
from typing import Any, Optional

from ..events import get_logger

log = get_logger("chess_analysis")

DEPTH = 12
MATE_CP = 3000
VALUE = {1: 1, 2: 3, 3: 3, 4: 5, 5: 9, 6: 0}   # pawn, knight, bishop, rook, queen, king


def find_engine() -> Optional[str]:
    for cand in ("stockfish", "/usr/games/stockfish", "/usr/local/bin/stockfish", "/usr/bin/stockfish"):
        p = shutil.which(cand) or (cand if os.path.exists(cand) else None)
        if p:
            return p
    return None


def win_pct(cp: float) -> float:
    """Chance to win in percent for a centipawn score (the usual logistic curve)."""
    return 50.0 + 50.0 * (2.0 / (1.0 + math.exp(-0.00368208 * max(-MATE_CP, min(MATE_CP, cp)))) - 1.0)


def _is_sacrifice(board_before, move) -> bool:
    """A knight/bishop/rook/queen moved onto a square where it can be taken for less than it is worth."""
    import chess

    piece = board_before.piece_at(move.from_square)
    if piece is None or VALUE.get(piece.piece_type, 0) < 3:
        return False
    captured = board_before.piece_at(move.to_square)
    gained = VALUE.get(captured.piece_type, 0) if captured else 0
    b = board_before.copy()
    b.push(move)
    mover = piece.color
    attackers = b.attackers(not mover, move.to_square)
    if not attackers:
        return False
    cheapest = min(VALUE.get(b.piece_type_at(sq), 9) or 9 for sq in attackers)
    defended = bool(b.attackers(mover, move.to_square))
    value = VALUE[piece.piece_type]
    return value - gained >= 2 and (not defended or cheapest < value)


def _scores_from_engine(boards: list, path: str) -> list[dict]:
    import chess.engine

    out: list[dict] = []
    with chess.engine.SimpleEngine.popen_uci(path) as eng:
        try:
            eng.configure({"Threads": 1, "Hash": 64})
        except Exception:
            pass
        for b in boards:
            if b.is_game_over():
                cp = -MATE_CP if b.is_checkmate() else 0
                out.append({"cp": cp, "best": None, "second": None})
                continue
            infos = eng.analyse(b, chess.engine.Limit(depth=DEPTH), multipv=2)
            best = infos[0]["score"].pov(b.turn).score(mate_score=MATE_CP)
            second = infos[1]["score"].pov(b.turn).score(mate_score=MATE_CP) if len(infos) > 1 else None
            pv = infos[0].get("pv") or []
            out.append({"cp": best, "best": pv[0] if pv else None, "second": second})
    return out


def _scores_from_comments(game, boards: list) -> Optional[list[dict]]:
    """Evaluations written in the PGN ([%eval ...]), side-to-move point of view."""
    nodes = [game] + list(game.mainline())
    out: list[dict] = []
    for node, b in zip(nodes, boards):
        ev = node.eval()
        if ev is None:
            if b.is_game_over():
                out.append({"cp": -MATE_CP if b.is_checkmate() else 0, "best": None, "second": None})
                continue
            return None
        out.append({"cp": ev.pov(b.turn).score(mate_score=MATE_CP), "best": None, "second": None})
    return out


def analyze(pgn_moves: str) -> Optional[list[dict]]:
    """One dict per ply: cp (white point of view after the move), label, best (SAN of the better move), loss, before/after."""
    import chess
    import chess.pgn

    game = chess.pgn.read_game(io.StringIO(pgn_moves))
    if game is None:
        return None
    board = game.board()
    boards = [board.copy()]
    moves = []
    for mv in game.mainline_moves():
        moves.append(mv)
        board.push(mv)
        boards.append(board.copy())
    if not moves:
        return None
    scores = None
    engine = find_engine()
    if engine:
        try:
            scores = _scores_from_engine(boards, engine)
        except Exception as e:  # never break the video because of the review
            log.warning("engine analysis failed: %s", e)
    if scores is None:
        scores = _scores_from_comments(game, boards)
    if scores is None:
        return None
    res: list[dict] = []
    for i, mv in enumerate(moves):
        b = boards[i]
        mover_white = b.turn == chess.WHITE
        before = scores[i]["cp"]                    # mover point of view
        after = -scores[i + 1]["cp"]                # mover point of view after the move
        wp_before, wp_after = win_pct(before), win_pct(after)
        loss = max(0.0, wp_before - wp_after)
        best_move = scores[i]["best"]
        played_best = best_move is not None and best_move == mv
        label = ""
        if boards[i + 1].is_checkmate():
            label = "mate"
        elif loss >= 20:
            label = "blunder"
        elif loss >= 10:
            label = "mistake"
        elif loss >= 5:
            label = "inaccuracy"
        elif best_move is not None and loss <= 2.5:
            second = scores[i]["second"]
            gap = (wp_before - win_pct(second)) if second is not None else 0.0
            if _is_sacrifice(b, mv) and wp_after >= 45 and wp_before <= 88:
                label = "brilliant"
            elif played_best and gap >= 15 and wp_before < 92:
                label = "great"
        res.append({
            "cp": after if mover_white else -after, "label": label, "loss": round(loss, 1),
            "best": b.san(best_move) if best_move is not None and not played_best else None,
            "before": round((before if mover_white else -before) / 100, 1),
            "after": round((after if mover_white else -after) / 100, 1),
        })
    return res


# --------------------------------------------------------------------------- explanations
LABEL_TEXT = {
    "en": {"brilliant": "Brilliant!", "great": "Great move!", "inaccuracy": "Inaccuracy", "mistake": "Mistake",
           "blunder": "Blunder!", "mate": "Checkmate"},
    "ru": {"brilliant": "Блестяще!", "great": "Отличный ход!", "inaccuracy": "Неточность", "mistake": "Ошибка",
           "blunder": "Зевок!", "mate": "Мат"},
    "uz": {"brilliant": "Ajoyib!", "great": "Zo'r yurish!", "inaccuracy": "Noaniqlik", "mistake": "Xato",
           "blunder": "Qo'pol xato!", "mate": "Mot"},
}
LANG_NAME = {"en": "English", "ru": "Russian", "uz": "Uzbek"}


def _template(entry: dict, san: str, lang: str) -> str:
    best = entry.get("best")
    lab = entry["label"]
    t = {
        "en": {"brilliant": "A sacrifice that pays off", "great": "The only move that keeps the advantage",
               "bad": "Better was {b}", "bad0": "This gives the advantage away"},
        "ru": {"brilliant": "Жертва, которая выигрывает", "great": "Единственный ход, сохраняющий преимущество",
               "bad": "Лучше было {b}", "bad0": "Этот ход отдаёт преимущество"},
        "uz": {"brilliant": "Qurbon, u g'alaba keltiradi", "great": "Ustunlikni saqlaydigan yagona yurish",
               "bad": "Yaxshisi {b} edi", "bad0": "Bu yurish ustunlikni boy beradi"},
    }[lang]
    if lab in ("brilliant", "great"):
        return t[lab]
    return t["bad"].format(b=best) if best else t["bad0"]


def explain(plies: list[dict], analysis: list[dict], lang: str, boards_fen: list[str], limit: int = 5) -> dict[str, str]:
    """Short notes for the most important moves (an LLM explains the idea, a template is the fallback)."""
    lang = lang if lang in LABEL_TEXT else "en"
    ranked = sorted((i for i, a in enumerate(analysis) if a["label"] in ("brilliant", "great", "mistake", "blunder")),
                    key=lambda i: (analysis[i]["label"] not in ("brilliant", "blunder"), -analysis[i]["loss"]))[:limit]
    notes = {str(i): _template(analysis[i], plies[i]["san"], lang) for i in ranked}
    if not ranked:
        return notes
    try:
        from . import llm

        if not llm.is_configured():
            return notes
        items = [{"n": k, "move": f"{plies[i]['no']}{'.' if plies[i]['white'] else '...'} {plies[i]['san']}",
                  "verdict": analysis[i]["label"], "fen_before": boards_fen[i], "better_move": analysis[i]["best"],
                  "eval_before": analysis[i]["before"], "eval_after": analysis[i]["after"]}
                 for k, i in enumerate(ranked)]
        user = (f"For each chess move below explain in ONE short sentence (max 12 words, language: {LANG_NAME[lang]}) "
                "WHY the verdict is right: what is attacked, lost, defended or threatened. Evaluations are in pawns "
                "from White's point of view. Use only facts visible in the position; never invent moves other than "
                "move/better_move. No move numbers in the sentence.\n"
                f"{json.dumps(items, ensure_ascii=False)}\n"
                'Return JSON: {"notes": ["sentence for item 0", "sentence for item 1", ...]} in the same order.')
        data = llm.chat_json([{"role": "system", "content": "You are a chess coach writing very short captions. Reply with JSON only."},
                              {"role": "user", "content": user}], temperature=0.4, max_tokens=600)
        got = data.get("notes") if isinstance(data, dict) else None
        if isinstance(got, list):
            for k, i in enumerate(ranked):
                if k < len(got) and isinstance(got[k], str) and 3 < len(got[k].strip()) < 120:
                    notes[str(i)] = got[k].strip()
    except Exception as e:
        log.warning("LLM explanations skipped: %s", e)
    return notes
