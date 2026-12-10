import asyncio
import json
import time

import pytest

import playlist_manager as pm


@pytest.mark.asyncio
async def test_1000_users_concurrent_playlist_stress(tmp_path, monkeypatch):
    """
    Stress test với 1,000 người dùng hoạt động đồng thời:
    Tạo playlist, thêm bài, shuffle, đổi tên, xóa bài, list & verify toàn vẹn 100% file JSON.
    """
    monkeypatch.setattr(pm, "PLAYLISTS_DIR", tmp_path)

    async def simulate_user(uid: int):
        uname = f"User_{uid}"
        pl_name = f"mix_{uid}"
        await asyncio.to_thread(pm.create_playlist, uid, uname, pl_name, "Stress test")

        tracks = [
            pm.build_track_from_ytdl(
                {
                    "title": f"Song {i} for {uid}",
                    "id": f"vid{uid:04d}_{i:03d}",
                    "webpage_url": f"https://www.youtube.com/watch?v=vid{uid:04d}_{i:03d}",
                    "duration": 180 + i,
                    "uploader": f"Artist {i}",
                }
            )
            for i in range(5)
        ]
        await asyncio.to_thread(pm.add_tracks, uid, pl_name, tracks)
        await asyncio.to_thread(pm.shuffle_playlist, uid, pl_name)
        await asyncio.to_thread(pm.remove_track, uid, pl_name, 1)

        new_name = f"fav_{uid}"
        await asyncio.to_thread(pm.rename_playlist, uid, pl_name, new_name)
        loaded = await asyncio.to_thread(pm.get_playlist, uid, new_name)
        assert len(loaded["tracks"]) == 4
        assert loaded["owner_id"] == uid

    start = time.perf_counter()
    await asyncio.gather(*(simulate_user(10_000 + i) for i in range(1000)))
    elapsed = time.perf_counter() - start

    # Kiểm tra trực tiếp file JSON trên đĩa không có file lỗi hay file .tmp sót lại
    json_files = list(tmp_path.rglob("*.json"))
    tmp_files = list(tmp_path.rglob("*.tmp"))
    assert len(json_files) == 1000
    assert len(tmp_files) == 0

    # Sample verify random 50 files
    for jf in json_files[::20]:
        parsed = json.loads(jf.read_text(encoding="utf-8"))
        assert len(parsed["tracks"]) == 4

    # Test same-user concurrent writes không corrupt JSON
    hot_uid = 999999
    await asyncio.to_thread(pm.create_playlist, hot_uid, "HotUser", "CON", "Reserved name test")
    await asyncio.gather(
        *(
            asyncio.to_thread(
                pm.add_track,
                hot_uid,
                "CON",
                {"title": f"Concurrent-{k}", "url": f"https://youtu.be/{k}", "webpage_url": f"https://youtu.be/{k}", "duration": 60, "source": "youtube"},
            )
            for k in range(30)
        )
    )
    hot_pl = await asyncio.to_thread(pm.get_playlist, hot_uid, "CON")
    assert len(hot_pl["tracks"]) == 30
    print(f"\n[1000-user stress test finished in {elapsed:.2f}s]")
