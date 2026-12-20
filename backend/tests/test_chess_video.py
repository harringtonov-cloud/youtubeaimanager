"""Chess Shorts: game parsing, ideas, scripts and a real (small) render."""
import json
import shutil

import pytest

chess = pytest.importorskip("chess")

from app.models import Idea, Video  # noqa: E402
from app.services import chess_video as cv  # noqa: E402
from app.settings_store import update_settings  # noqa: E402

OPERA_MOVES = cv.OPERA.split("\n\n", 1)[1]


def test_classic_games_are_legal_and_converted():
    plies = cv.build_plies(OPERA_MOVES)
    assert len(plies) == 33
    last = plies[-1]
    assert last["mate"] and last["san"] == "Rd8#" and last["white"]
    assert plies[6]["captured"] == "p"          # 4. dxe5 takes a pawn
    assert any(p["castle"] for p in plies)      # 12. O-O-O
    assert len(last["board"]) < 32


def test_make_ideas_uses_classics_when_offline(db, monkeypatch):
    monkeypatch.setattr(cv, "fetch_candidates", lambda: [])
    assert cv.make_ideas(db, 5) == 2            # the two embedded games, never twice
    assert cv.make_ideas(db, 5) == 0
    idea = db.query(Idea).first()
    assert idea.source == "chess" and idea.status == "approved"
    assert json.loads(idea.angle)["pgn"]


def test_script_and_render(db, monkeypatch, tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg missing")
    monkeypatch.setattr(cv, "fetch_candidates", lambda: [])
    cv.make_ideas(db, 1)
    idea = db.query(Idea).first()
    video = Video(idea_id=idea.id, title=idea.topic)
    db.add(video)
    db.commit()
    from app.services import scriptwriter

    scriptwriter.write_script(db, video)
    assert video.script["kind"] == "chess" and video.script["voiceover"]
    monkeypatch.setattr(cv, "TARGET_MOVES_S", 6.0)
    monkeypatch.setattr(cv, "MAX_SHOWN_PLIES", 12)   # long game path: jump to the last stretch
    from app.services import video_creator

    update_settings(db, {"music_enabled": False})
    video_creator.render_video(db, video)
    assert video.video_key and 8 < video.duration_seconds < 40


def test_chess_switch_sets_up_the_channel(db):
    s = update_settings(db, {"niche": "cats", "tone": "funny", "sfx_enabled": True, "long_videos_enabled": True})
    assert s.niche == "cats"
    s = update_settings(db, {"chess_mode": True, "niche": "cats"})
    assert "chess" in s.niche and "music only" in s.tone and not s.sfx_enabled and not s.long_videos_enabled


def test_delete_all_buttons(client, db):  # unpublished only here; the YouTube call is covered by the published test below
    db.add(Idea(topic="idea to remove", fingerprint="d1", status="new"))
    db.add(Video(title="planned video", status="planned"))
    db.commit()
    assert client.post("/api/videos/delete-all").json()["deleted"] == 1
    assert client.post("/api/ideas/delete-all").json()["deleted"] == 1
    assert client.get("/api/videos").json()["total"] == 0


def test_delete_all_removes_published_from_youtube_too(client, db, monkeypatch):
    from app.models import Publication
    from app.services import youtube

    calls = []
    monkeypatch.setattr(youtube, "api", lambda db_, method, url, params=None, **k: calls.append((method, params)) or {})
    v = Video(title="live video", status="published")
    db.add(v)
    db.commit()
    db.add(Publication(video_id=v.id, status="published", youtube_video_id="abc123"))
    db.commit()
    r = client.post("/api/videos/delete-all").json()
    assert r["deleted"] == 1 and r["failed"] == 0
    assert calls == [("DELETE", {"id": "abc123"})]
    assert client.get("/api/videos").json()["total"] == 0


def test_delete_selected_videos(client, db):
    a, b, c = (Video(title=n, status="planned") for n in "abc")
    db.add_all([a, b, c])
    db.commit()
    r = client.post("/api/videos/delete-selected", json={"ids": [a.id, c.id]}).json()
    assert r["deleted"] == 2 and r["ok"]
    assert client.get("/api/videos").json()["total"] == 1


def test_publish_immediately_ignores_the_schedule(db, monkeypatch):
    from datetime import timedelta

    from app.models import READY, utcnow
    from app.services import publisher, youtube

    monkeypatch.setattr(youtube, "is_connected", lambda d: True)
    monkeypatch.setattr(youtube, "quota_blocked", lambda d: False)
    v = Video(title="ready video", status=READY, approved=True, scheduled_at=utcnow() + timedelta(days=2))
    db.add(v)
    db.commit()
    assert publisher.due_videos(db) == []                      # waits for its slot
    update_settings(db, {"publish_immediately": True})
    assert publisher.due_videos(db) == [v.id]                  # published at once


def test_chess_channel_ignores_leftover_ai_ideas(db):
    from app.services import director

    db.add(Idea(topic="Why do cats purr in the dark", fingerprint="old1", status="new", source="director", score=90))
    db.commit()
    update_settings(db, {"chess_mode": True})
    assert director._free_idea(db) is None
    assert director._pool_size(db) == 0
    db.add(Idea(topic="A vs B", fingerprint="c1", status="approved", source="chess", score=95))
    db.commit()
    assert director._free_idea(db).source == "chess"


def test_engine_review_labels_and_clocks():
    from app.services import chess_analysis as ca

    pgn = ("1. e4 { [%clk 0:03:00] } e5 { [%clk 0:03:00] } 2. Qh5 { [%clk 0:02:58] } Nc6 { [%clk 0:02:57] } "
           "3. Bc4 { [%clk 0:02:50] } Nf6?? { [%clk 0:02:40] } 4. Qxf7# { [%clk 0:02:30] } 1-0")
    plies = cv.build_plies(pgn)
    assert plies[0]["clock"] == 180 and plies[-1]["clock"] == 150 and plies[0]["fen"].startswith("rnbqkbnr")
    if not ca.find_engine():
        pytest.skip("stockfish missing")
    res = ca.analyze(pgn)
    assert res and len(res) == len(plies)
    assert res[-1]["label"] == "mate"
    assert res[5]["label"] in ("blunder", "mistake") and res[5]["best"]   # 3...Nf6?? allows mate in one
    notes = ca.explain(plies, res, "en", [p["fen"] for p in plies])
    assert notes and all(isinstance(v, str) and v for v in notes.values())


def test_chess_music_is_generated(tmp_path):
    out = tmp_path / "m.wav"
    cv.make_chess_music(out, 5, 2)
    assert out.stat().st_size > 100_000


def test_piece_pictures_are_bundled():
    for c in "wb":
        for p in "KQRBNP":
            assert (cv.ASSETS / f"{c}{p}.png").exists()
    assert (cv.ASSETS / "CREDITS.txt").exists()


def test_event_title_and_texts_follow_the_channel_language():
    assert cv.event_title("FIDE World Championship 2026: Round 7", "uz") == "FIDE Jahon chempionati 2026: tur 7"
    assert cv.event_title("", "uz") == "SHAXMAT" and cv.event_title("Tata Steel Masters", "en") == "Tata Steel Masters"
    t = cv.TEXT[cv._lang("uz")]
    assert t["cta"] == "LAYK VA OBUNA" and "Izohda" in t["ask"] and cv.result_phrase("1/2-1/2", "uz") == "DURANG"


def test_result_marks_for_win_loss_draw():
    board = {4: "K", 60: "k", 0: "R"}
    assert cv.result_marks(board, "1-0") == {4: "win", 60: "loss"}
    assert cv.result_marks(board, "0-1") == {4: "loss", 60: "win"}
    assert cv.result_marks(board, "1/2-1/2") == {4: "draw", 60: "draw"}
    assert cv.result_marks(board, "*") == {}


def test_immediate_publishing_keeps_an_even_gap(db, monkeypatch):
    from datetime import timedelta

    from app.models import READY, Publication, utcnow
    from app.services import publisher, youtube

    monkeypatch.setattr(youtube, "is_connected", lambda d: True)
    monkeypatch.setattr(youtube, "quota_blocked", lambda d: False)
    update_settings(db, {"publish_immediately": True, "auto_publish_enabled": True, "require_manual_approval": False, "publish_times": ["01:00", "05:00", "09:00", "13:00", "17:00", "21:00"]})
    old = Video(title="published an hour ago", status="published")
    nxt = Video(title="ready video", status=READY, approved=True, scheduled_at=utcnow() + timedelta(days=3))
    db.add_all([old, nxt])
    db.commit()
    db.add(Publication(video_id=old.id, status="published", youtube_video_id="x1", created_at=utcnow() - timedelta(hours=1)))
    db.commit()
    assert publisher.due_videos(db) == []                  # 6 per day: next one only after ~3.6 hours
    pub = db.query(Publication).first()
    pub.created_at = utcnow() - timedelta(hours=4)
    db.commit()
    assert publisher.due_videos(db) == [nxt.id]


def test_fresh_game_outranks_old_one():
    import datetime as dt
    import chess.pgn, io
    from app.services import chess_video as cv

    def game(date):
        g = chess.pgn.read_game(io.StringIO(f'[White "A"]\n[Black "B"]\n[WhiteElo "2700"]\n[BlackElo "2700"]\n[Result "1-0"]\n[Date "{date}"]\n\n1. e4 e5 1-0'))
        return g
    today = dt.date.today()
    assert cv._score(game(today.strftime("%Y.%m.%d"))) > cv._score(game("2019.01.01")) + 500


def test_generate_ideas_in_chess_mode_uses_chess(db, monkeypatch):
    from app.services import chess_video, director

    called = {}
    monkeypatch.setattr(chess_video, "make_ideas", lambda d, n=2: called.setdefault("n", n))
    update_settings(db, {"chess_mode": True})
    director.generate_ideas(db, 3)
    assert called["n"] == 3


def test_promo_line_in_description(db):
    from app.services import seo
    from app.settings_store import get_settings

    desc = "Great story.\n\nSubscribe for more: https://x\n\n#Shorts"
    assert seo._with_promo(desc, get_settings(db)) == desc          # off by default
    update_settings(db, {"promo_enabled": True, "promo_url": "grandplayax.online"})
    out = seo._with_promo(desc, get_settings(db))
    assert "https://grandplayax.online" in out and out.endswith("#Shorts") and out.count("grandplayax.online") == 1
    assert seo._with_promo(out, get_settings(db)) == out            # not added twice


def test_promo_on_video_itself(db):
    from app.services import subtitles, video_creator

    assert video_creator.promo_text(update_settings(db, {"promo_enabled": False})) == ""
    s = update_settings(db, {"promo_enabled": True, "promo_url": "https://grandplayax.online/"})
    assert video_creator.promo_text(s) == "grandplayax.online"
    ass = subtitles.to_ass([], total=20.0, promo="grandplayax.online")
    assert ass.count("grandplayax.online") == 2 and "Style: Promo," in ass and "\\t(" in ass
    assert "grandplayax" not in subtitles.to_ass([], total=20.0)
