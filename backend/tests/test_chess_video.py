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


def test_delete_all_buttons(client, db):
    db.add(Idea(topic="idea to remove", fingerprint="d1", status="new"))
    db.add(Video(title="planned video", status="planned"))
    db.commit()
    assert client.post("/api/videos/delete-all").json()["deleted"] == 1
    assert client.post("/api/ideas/delete-all").json()["deleted"] == 1
    assert client.get("/api/videos").json()["total"] == 0
