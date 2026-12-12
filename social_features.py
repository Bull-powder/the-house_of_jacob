from datetime import datetime, timedelta
from flask import Blueprint, render_template, request, redirect, url_for, session, flash, abort
from werkzeug.utils import secure_filename
from pathlib import Path
import mimetypes
import uuid
import os
import json
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

social = Blueprint("social", __name__)
_SCHEMA_READY = False
_AUDIO_EXTENSIONS = {"mp3", "m4a", "wav", "ogg", "aac", "webm"}
_STORY_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "webp", "mp4", "webm", "mov"}


def register_social_features(app, get_db, login_required, save_upload, media_url):
    """Add stories, post audio, follows, public profiles and profile settings."""
    is_postgres = os.environ.get("HOUSE_OF_JACOB_STORAGE", "sqlite").strip().lower() == "postgres"

    def ensure_social_schema():
        global _SCHEMA_READY
        if _SCHEMA_READY:
            return
        with get_db() as db:
            if is_postgres:
                db.execute("""ALTER TABLE posts ADD COLUMN IF NOT EXISTS music_path TEXT NOT NULL DEFAULT ''""")
                db.execute("""ALTER TABLE posts ADD COLUMN IF NOT EXISTS music_title TEXT NOT NULL DEFAULT ''""")
                db.execute("""CREATE TABLE IF NOT EXISTS follows (
                    follower_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    followed_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (follower_id, followed_id),
                    CHECK (follower_id <> followed_id))""")
                db.execute("""CREATE TABLE IF NOT EXISTS stories (
                    id BIGSERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    media_path TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    caption TEXT NOT NULL DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    expires_at TIMESTAMP NOT NULL)""")
                db.execute("CREATE INDEX IF NOT EXISTS idx_stories_expiry ON stories(expires_at)")
                db.execute("CREATE INDEX IF NOT EXISTS idx_follows_followed ON follows(followed_id)")
                db.execute("""ALTER TABLE stories ADD COLUMN IF NOT EXISTS music_path TEXT NOT NULL DEFAULT ''""")
                db.execute("""ALTER TABLE stories ADD COLUMN IF NOT EXISTS music_title TEXT NOT NULL DEFAULT ''""")
            else:
                columns = {row["name"] for row in db.execute("PRAGMA table_info(posts)").fetchall()}
                if "music_path" not in columns:
                    db.execute("ALTER TABLE posts ADD COLUMN music_path TEXT NOT NULL DEFAULT ''")
                if "music_title" not in columns:
                    db.execute("ALTER TABLE posts ADD COLUMN music_title TEXT NOT NULL DEFAULT ''")
                db.execute("""CREATE TABLE IF NOT EXISTS follows (
                    follower_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    followed_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (follower_id, followed_id),
                    CHECK (follower_id <> followed_id))""")
                db.execute("""CREATE TABLE IF NOT EXISTS stories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    media_path TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    caption TEXT NOT NULL DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    expires_at TIMESTAMP NOT NULL)""")
                db.execute("CREATE INDEX IF NOT EXISTS idx_stories_expiry ON stories(expires_at)")
                db.execute("CREATE INDEX IF NOT EXISTS idx_follows_followed ON follows(followed_id)")
                story_columns = {row["name"] for row in db.execute("PRAGMA table_info(stories)").fetchall()}
                if "music_path" not in story_columns:
                    db.execute("ALTER TABLE stories ADD COLUMN music_path TEXT NOT NULL DEFAULT ''")
                if "music_title" not in story_columns:
                    db.execute("ALTER TABLE stories ADD COLUMN music_title TEXT NOT NULL DEFAULT ''")
        _SCHEMA_READY = True

    @app.before_request
    def _ensure_social_tables():
        ensure_social_schema()

    @app.context_processor
    def _social_template_context():
        data = {"stories": [], "follower_count": 0, "following_count": 0, "likes_count": 0}
        uid = session.get("user_id")
        if not uid:
            return data
        try:
            with get_db() as db:
                data["stories"] = [dict(row) for row in db.execute("""
                    SELECT s.id, s.user_id, s.media_path, s.media_type, s.caption, s.music_path, s.music_title, s.created_at,
                           u.display_name, u.profile_image
                    FROM stories s JOIN users u ON u.id=s.user_id
                    WHERE s.expires_at > CURRENT_TIMESTAMP
                    ORDER BY s.created_at DESC, s.id DESC LIMIT 40
                """).fetchall()]
                row = db.execute("SELECT COUNT(*) AS n FROM follows WHERE followed_id=?", (uid,)).fetchone()
                data["follower_count"] = row["n"]
                row = db.execute("SELECT COUNT(*) AS n FROM follows WHERE follower_id=?", (uid,)).fetchone()
                data["following_count"] = row["n"]
                row = db.execute("""SELECT COUNT(*) AS n FROM reactions r JOIN posts p ON p.id=r.post_id WHERE p.user_id=? AND r.reaction='like'""", (uid,)).fetchone()
                data["likes_count"] = row["n"]
        except Exception:
            app.logger.exception("Could not load social feed context")
        return data

    @social.route("/stories/create", methods=["POST"])
    @login_required
    def create_story():
        upload = request.files.get("story_media")
        caption = request.form.get("caption", "").strip()[:180]
        if not upload or not upload.filename:
            flash("Choose a photo or video for your story.")
            return redirect(url_for("dashboard"))
        safe = secure_filename(upload.filename)
        ext = safe.rsplit(".", 1)[-1].lower() if "." in safe else ""
        if ext not in _STORY_EXTENSIONS:
            flash("Stories support PNG, JPG, GIF, WEBP, MP4, WEBM, or MOV.")
            return redirect(url_for("dashboard"))
        media_type = "video" if ext in {"mp4", "webm", "mov"} else "image"
        music_upload = request.files.get("story_music")
        online_preview = request.form.get("story_music_url", "").strip()
        music_title = request.form.get("story_music_title", "").strip()[:120]
        music_path = ""
        if online_preview:
            parsed = urlparse(online_preview)
            if parsed.scheme != "https" or parsed.hostname not in {"audio-ssl.itunes.apple.com", "audio.itunes.apple.com"}:
                flash("Choose a valid online song preview from the music catalog.")
                return redirect(url_for("dashboard") + "#stories")
            music_path = online_preview
        elif music_upload and music_upload.filename:
            music_safe = secure_filename(music_upload.filename)
            music_ext = music_safe.rsplit(".", 1)[-1].lower() if "." in music_safe else ""
            if music_ext not in _AUDIO_EXTENSIONS:
                flash("Story music must be MP3, M4A, WAV, OGG, AAC, or WEBM.")
                return redirect(url_for("dashboard") + "#stories")
            try:
                music_path = save_upload(music_upload, "story-music", uuid.uuid4().hex + "." + music_ext,
                                         mimetypes.guess_type(music_safe)[0] or "audio/mpeg")
                music_title = music_title or Path(music_safe).stem
            except Exception:
                app.logger.exception("Story music upload failed")
                flash("Story music could not be uploaded.")
                return redirect(url_for("dashboard") + "#stories")
        stored_name = uuid.uuid4().hex + "." + ext
        content_type = mimetypes.guess_type(safe)[0] or ("video/mp4" if media_type == "video" else "image/jpeg")
        try:
            media_path = save_upload(upload, "stories", stored_name, content_type)
            with get_db() as db:
                db.execute(
                    "INSERT INTO stories (user_id,media_path,media_type,caption,music_path,music_title,expires_at) VALUES (?,?,?,?,?,?,?)",
                    (session["user_id"], media_path, media_type, caption, music_path, music_title, datetime.utcnow() + timedelta(hours=24))
                )
            flash("Your story is live for 24 hours.")
        except Exception:
            app.logger.exception("Story upload failed")
            flash("The story could not be uploaded. Please try again.")
        return redirect(url_for("dashboard") + "#stories")

    @social.route("/stories/<int:story_id>")
    @login_required
    def view_story(story_id):
        with get_db() as db:
            story = db.execute("""
                SELECT s.*, u.display_name, u.profile_image
                FROM stories s JOIN users u ON u.id=s.user_id
                WHERE s.id=? AND s.expires_at > CURRENT_TIMESTAMP
            """, (story_id,)).fetchone()
        if not story:
            flash("That story has expired or is no longer available.")
            return redirect(url_for("dashboard"))
        return render_template("story.html", story=story, media_url=media_url)

    @social.route("/people/<int:person_id>")
    @login_required
    def public_profile(person_id):
        with get_db() as db:
            person = db.execute("SELECT id,display_name,bio,interests,profile_image,created_at FROM users WHERE id=?", (person_id,)).fetchone()
            if not person:
                abort(404)
            counts = db.execute("""
                SELECT
                  (SELECT COUNT(*) FROM follows WHERE followed_id=?) AS followers,
                  (SELECT COUNT(*) FROM follows WHERE follower_id=?) AS following,
                  (SELECT COUNT(*) FROM posts WHERE user_id=?) AS posts,
                  (SELECT COUNT(*) FROM reactions r JOIN posts p ON p.id=r.post_id WHERE p.user_id=? AND r.reaction='like') AS likes
            """, (person_id, person_id, person_id, person_id)).fetchone()
            follows = False
            if person_id != session["user_id"]:
                follows = bool(db.execute("SELECT 1 FROM follows WHERE follower_id=? AND followed_id=?", (session["user_id"], person_id)).fetchone())
            posts = [dict(p) for p in db.execute("""
                SELECT id,user_id,content,media_path,media_type,music_path,music_title,created_at
                FROM posts WHERE user_id=? ORDER BY created_at DESC,id DESC LIMIT 60
            """, (person_id,)).fetchall()]
        return render_template("public_profile.html", person=person, counts=counts, follows=follows, profile_posts=posts, media_url=media_url)

    @social.route("/people/<int:person_id>/follow", methods=["POST"])
    @login_required
    def toggle_follow(person_id):
        if person_id == session["user_id"]:
            flash("You cannot follow your own profile.")
            return redirect(url_for("social.public_profile", person_id=person_id))
        with get_db() as db:
            exists = db.execute("SELECT id FROM users WHERE id=?", (person_id,)).fetchone()
            if not exists:
                abort(404)
            current = db.execute("SELECT 1 FROM follows WHERE follower_id=? AND followed_id=?", (session["user_id"], person_id)).fetchone()
            if current:
                db.execute("DELETE FROM follows WHERE follower_id=? AND followed_id=?", (session["user_id"], person_id))
                flash("You unfollowed this member.")
            else:
                db.execute("INSERT INTO follows (follower_id,followed_id) VALUES (?,?)", (session["user_id"], person_id))
                flash("You are now following this member.")
        if request.form.get("return_to") == "feed":
            post_id = request.form.get("post_id", "").strip()
            if post_id.isdigit():
                return redirect(url_for("dashboard") + "#post-" + post_id)
            return redirect(url_for("dashboard"))
        return redirect(url_for("social.public_profile", person_id=person_id))

    @social.route("/posts/<int:post_id>/music", methods=["POST"])
    @login_required
    def attach_music(post_id):
        upload = request.files.get("music_file")
        title = request.form.get("music_title", "").strip()[:120]
        if not upload or not upload.filename:
            flash("Choose an audio file to attach to your post.")
            return redirect(url_for("dashboard") + "#post-" + str(post_id))
        safe = secure_filename(upload.filename)
        ext = safe.rsplit(".", 1)[-1].lower() if "." in safe else ""
        if ext not in _AUDIO_EXTENSIONS:
            flash("Music files must be MP3, M4A, WAV, OGG, AAC, or WEBM audio.")
            return redirect(url_for("dashboard") + "#post-" + str(post_id))
        with get_db() as db:
            post = db.execute("SELECT id,user_id FROM posts WHERE id=?", (post_id,)).fetchone()
            if not post:
                abort(404)
            if post["user_id"] != session["user_id"]:
                abort(403)
            try:
                stored_name = uuid.uuid4().hex + "." + ext
                content_type = mimetypes.guess_type(safe)[0] or "audio/mpeg"
                music_path = save_upload(upload, "music", stored_name, content_type)
                db.execute("UPDATE posts SET music_path=?, music_title=? WHERE id=?", (music_path, title or Path(safe).stem, post_id))
            except Exception:
                app.logger.exception("Post music upload failed")
                flash("The music upload failed. Please try a smaller audio file.")
                return redirect(url_for("dashboard") + "#post-" + str(post_id))
        flash("Music added to your post.")
        return redirect(url_for("dashboard") + "#post-" + str(post_id))


    @social.route("/posts/<int:post_id>/music/search", methods=["GET", "POST"])
    @login_required
    def search_online_music(post_id):
        with get_db() as db:
            post = db.execute("SELECT id,user_id FROM posts WHERE id=?", (post_id,)).fetchone()
            if not post:
                abort(404)
            if post["user_id"] != session["user_id"]:
                abort(403)

        if request.method == "POST":
            preview_url = request.form.get("preview_url", "").strip()
            title = request.form.get("track_title", "").strip()[:120]
            parsed = urlparse(preview_url)
            allowed_hosts = {"audio-ssl.itunes.apple.com", "audio.itunes.apple.com"}
            if parsed.scheme != "https" or parsed.hostname not in allowed_hosts or not title:
                flash("Please choose a valid song preview from the online search results.")
                return redirect(url_for("social.search_online_music", post_id=post_id))
            with get_db() as db:
                db.execute("UPDATE posts SET music_path=?, music_title=? WHERE id=? AND user_id=?",
                           (preview_url, title, post_id, session["user_id"]))
            flash("Online song preview added to your post.")
            return redirect(url_for("dashboard") + "#post-" + str(post_id))

        query = request.args.get("q", "").strip()[:100]
        tracks = []
        error = ""
        if query:
            try:
                params = urlencode({"term": query, "media": "music", "entity": "song", "limit": 15, "country": "KE"})
                req = Request("https://itunes.apple.com/search?" + params, headers={"User-Agent": "HouseOfJacob/1.0"})
                with urlopen(req, timeout=8) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                for item in payload.get("results", []):
                    preview = item.get("previewUrl", "")
                    host = urlparse(preview).hostname if preview else None
                    if preview and host in {"audio-ssl.itunes.apple.com", "audio.itunes.apple.com"}:
                        tracks.append({
                            "title": item.get("trackName", "Unknown track"),
                            "artist": item.get("artistName", "Unknown artist"),
                            "preview_url": preview,
                            "artwork": item.get("artworkUrl100", ""),
                            "store_url": item.get("trackViewUrl", "")
                        })
            except Exception:
                app.logger.exception("Online music search failed")
                error = "Online music search is temporarily unavailable. Please try again later."
        return render_template("online_music.html", post_id=post_id, query=query, tracks=tracks, error=error)

    @social.route("/settings", methods=["GET", "POST"])
    @login_required
    def profile_settings():
        if request.method == "POST":
            display_name = request.form.get("display_name", "").strip()[:80]
            bio = request.form.get("bio", "").strip()[:240]
            interests = request.form.get("interests", "").strip()[:240]
            upload = request.files.get("profile_image")
            profile_image = None
            if not display_name:
                flash("Display name cannot be empty.")
                return redirect(url_for("social.profile_settings"))
            if upload and upload.filename:
                safe = secure_filename(upload.filename)
                ext = safe.rsplit(".", 1)[-1].lower() if "." in safe else ""
                if ext not in {"png", "jpg", "jpeg", "gif", "webp"}:
                    flash("Profile photos must be PNG, JPG, GIF, or WEBP.")
                    return redirect(url_for("social.profile_settings"))
                try:
                    content_type = mimetypes.guess_type(safe)[0] or "image/jpeg"
                    profile_image = save_upload(upload, "profiles", uuid.uuid4().hex + "." + ext, content_type)
                except Exception:
                    app.logger.exception("Settings profile photo upload failed")
                    flash("The profile photo could not be uploaded.")
                    return redirect(url_for("social.profile_settings"))
            with get_db() as db:
                if profile_image:
                    db.execute("UPDATE users SET display_name=?,bio=?,interests=?,profile_image=? WHERE id=?", (display_name,bio,interests,profile_image,session["user_id"]))
                else:
                    db.execute("UPDATE users SET display_name=?,bio=?,interests=? WHERE id=?", (display_name,bio,interests,session["user_id"]))
            flash("Your profile settings have been saved.")
            return redirect(url_for("social.profile_settings"))
        with get_db() as db:
            user = db.execute("SELECT id,display_name,email,bio,interests,profile_image,created_at FROM users WHERE id=?", (session["user_id"],)).fetchone()
        return render_template("profile_settings.html", user=user, media_url=media_url)


    @social.route("/community-rules")
    @login_required
    def community_rules():
        return render_template("community_rules.html")

    @social.route("/verification", methods=["GET", "POST"])
    @login_required
    def verification_request():
        with get_db() as db:
            if is_postgres:
                db.execute("""CREATE TABLE IF NOT EXISTS verification_requests (
                    id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    public_links TEXT NOT NULL, reason TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, reviewed_at TIMESTAMP)""")
            else:
                db.execute("""CREATE TABLE IF NOT EXISTS verification_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    public_links TEXT NOT NULL, reason TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, reviewed_at TIMESTAMP)""")
            current = db.execute("SELECT id,status,created_at FROM verification_requests WHERE user_id=? ORDER BY id DESC LIMIT 1",
                                 (session["user_id"],)).fetchone()
            if request.method == "POST":
                if current and current["status"] == "pending":
                    flash("Your verification request is already waiting for review.")
                    return redirect(url_for("social.verification_request"))
                public_links = request.form.get("public_links", "").strip()[:1200]
                reason = request.form.get("reason", "").strip()[:1000]
                if not public_links or not reason:
                    flash("Add public links and explain why the account should be verified.")
                    return redirect(url_for("social.verification_request"))
                db.execute("INSERT INTO verification_requests (user_id,public_links,reason,status) VALUES (?,?,?,'pending')",
                           (session["user_id"], public_links, reason))
                flash("Verification request submitted. A moderator must review it before any badge is shown.")
                return redirect(url_for("social.verification_request"))
        return render_template("verification.html", current=current)

    def livekit_env_status():
        # Log presence only; never log credential values.
        return {key: bool(os.environ.get(key, "").strip()) for key in ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET")}

    def livekit_configured():
        return all(livekit_env_status().values())

    def livekit_api_call(operation):
        from livekit import api
        async def run():
            api_url = os.environ["LIVEKIT_URL"].strip().replace("wss://", "https://", 1).replace("ws://", "http://", 1)
            client = api.LiveKitAPI(api_url,
                api_key=os.environ["LIVEKIT_API_KEY"].strip(),
                api_secret=os.environ["LIVEKIT_API_SECRET"].strip())
            try:
                return await operation(client)
            finally:
                await client.aclose()
        import asyncio
        return asyncio.run(run())

    def list_live_rooms():
        if not livekit_configured():
            return []
        from livekit import api
        async def operation(client):
            result = await client.room.list_rooms(api.ListRoomsRequest())
            return result.rooms
        rooms = livekit_api_call(operation)
        now = datetime.utcnow().timestamp()
        active = []
        for room in rooms:
            if not room.name.startswith("HOJ-LIVE-"):
                continue
            try:
                metadata = json.loads(room.metadata or "{}")
                started_at = float(metadata.get("started_at", 0))
            except (ValueError, TypeError):
                metadata, started_at = {}, 0
            if not started_at or now - started_at >= 1800:
                async def remove_expired(client, room_name=room.name):
                    return await client.room.delete_room(api.DeleteRoomRequest(room=room_name))
                livekit_api_call(remove_expired)
                continue
            active.append({"room_name": room.name, "host_name": metadata.get("host_name", "House of Jacob member"),
                "started_at": started_at, "remaining_seconds": max(0, int(1800 - (now - started_at)))})
        return active

    def get_live_room(room_name):
        if not livekit_configured() or not room_name or not room_name.startswith("HOJ-LIVE-"):
            return None
        from livekit import api
        async def operation(client):
            result = await client.room.list_rooms(api.ListRoomsRequest(names=[room_name]))
            return result.rooms[0] if result.rooms else None
        room = livekit_api_call(operation)
        if not room:
            return None
        try:
            metadata = json.loads(room.metadata or "{}")
            started_at = float(metadata.get("started_at", 0))
        except (ValueError, TypeError):
            return None
        if not started_at or datetime.utcnow().timestamp() - started_at >= 1800:
            async def remove_expired(client):
                return await client.room.delete_room(api.DeleteRoomRequest(room=room_name))
            livekit_api_call(remove_expired)
            return None
        return {"room": room, "metadata": metadata, "started_at": started_at}

    @social.route("/live", methods=["GET"])
    @login_required
    def live_access():
        env_status = livekit_env_status()
        app.logger.warning("LiveKit environment variable presence (values hidden): %s", env_status)
        room_name = request.args.get("room", "").strip()
        live_room = get_live_room(room_name) if room_name else None
        if room_name and not live_room:
            flash("That live broadcast has ended or expired.")
            return redirect(url_for("social.live_access"))
        with get_db() as db:
            user = db.execute("SELECT id,display_name,email FROM users WHERE id=?", (session["user_id"],)).fetchone()
        return render_template("live_access.html", configured=livekit_configured(), live_rooms=list_live_rooms(),
            live_room=live_room, room_name=room_name,
            is_host=bool(live_room and int(live_room["metadata"].get("host_id", -1)) == int(session["user_id"])),
            viewer_name=(user["display_name"] or user["email"] or "House of Jacob member"))

    @social.route("/live/start", methods=["POST"])
    @login_required
    def live_start():
        if not livekit_configured():
            flash("Live video is not configured yet. Please contact the site administrator.")
            return redirect(url_for("social.live_access"))
        try:
            room_name = f"HOJ-LIVE-{session['user_id']}"
            existing = next((r for r in list_live_rooms() if r["room_name"] == room_name), None)
            if existing:
                return redirect(url_for("social.live_access", room=room_name))
            from livekit import api
            with get_db() as db:
                user = db.execute("SELECT display_name,email FROM users WHERE id=?", (session["user_id"],)).fetchone()
            host_name = (user["display_name"] or user["email"] or "House of Jacob member")[:80]
            metadata = json.dumps({"host_id": int(session["user_id"]), "host_name": host_name,
                "started_at": datetime.utcnow().timestamp()})
            async def operation(client):
                return await client.room.create_room(api.CreateRoomRequest(
                    name=room_name, empty_timeout=60, max_participants=100, metadata=metadata))
            livekit_api_call(operation)
            return redirect(url_for("social.live_access", room=room_name))
        except Exception:
            app.logger.exception("Could not start LiveKit broadcast")
            flash("House of Jacob Live could not start right now. Please try again shortly.")
            return redirect(url_for("social.live_access"))

    @social.route("/live/token", methods=["POST"])
    @login_required
    def live_token():
        if not livekit_configured():
            return {"error": "Live video is not configured."}, 503
        payload = request.get_json(silent=True) or {}
        room_name = str(payload.get("room_name", "")).strip()
        live = get_live_room(room_name)
        if not live:
            return {"error": "This broadcast has ended."}, 410
        is_host = int(live["metadata"].get("host_id", -1)) == int(session["user_id"])
        from livekit import api
        with get_db() as db:
            user = db.execute("SELECT display_name,email FROM users WHERE id=?", (session["user_id"],)).fetchone()
        identity = f"hoj-user-{session['user_id']}"
        name = (user["display_name"] or user["email"] or "House of Jacob member")[:80]
        token = api.AccessToken(os.environ["LIVEKIT_API_KEY"].strip(), os.environ["LIVEKIT_API_SECRET"].strip()
            ).with_identity(identity).with_name(name).with_ttl(timedelta(minutes=31)).with_grants(
                api.VideoGrants(room_join=True, room=room_name, can_publish=is_host, can_subscribe=True)).to_jwt()
        return {"server_url": os.environ["LIVEKIT_URL"].strip(), "participant_token": token, "is_host": is_host,
            "remaining_seconds": max(0, int(1800 - (datetime.utcnow().timestamp() - live["started_at"])))}

    @social.route("/live/end", methods=["POST"])
    @login_required
    def live_end():
        payload = request.get_json(silent=True) or {}
        room_name = str(payload.get("room_name", "")).strip()
        live = get_live_room(room_name)
        if not live:
            return {"ok": True}
        if int(live["metadata"].get("host_id", -1)) != int(session["user_id"]):
            return {"error": "Only the broadcaster can end this live session."}, 403
        from livekit import api
        async def operation(client):
            return await client.room.delete_room(api.DeleteRoomRequest(room=room_name))
        try:
            livekit_api_call(operation)
            return {"ok": True}
        except Exception:
            app.logger.exception("Could not end LiveKit broadcast")
            return {"error": "Could not end the broadcast. Please retry."}, 502

    app.register_blueprint(social)
