import json
import logging
from pathlib import Path

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from . import profiles
from .auth import SAVED, credentials_from_info, load_credentials
from .channel import _channel_filter, video_record
from .exceptions import ChannelNotFoundException
from .likes import LIKES_PLAYLIST, liked_record
from .publish import WRITABLE_STATUS, thumbnail_upload, writable

logger = logging.getLogger("youtube3")

# The largest page the list endpoints return, which saves quota and requests.
PAGE_SIZE = 50


class YoutubeClient:
    def __init__(
        self, client_json_file=None, debug=False, *, token_file=None, service=None, profile=None, new_login=False
    ):
        """Log in and build the YouTube client.

        client_json_file: the OAuth client secrets file from the Google Cloud
        console. token_file: where the login is saved; by default token.json
        next to the client secrets. service: an already-built client, used
        instead of logging in. profile: act on that profile's channel (see
        youtube3.profiles). new_login, with a profile: log in in the browser
        even when a login is saved (youtube3 profiles add); it replaces the saved
        one only if it is for the profile's channel. debug is kept for
        compatibility and unused.
        """
        if profile is not None and token_file is not None:
            raise ValueError("give a profile or a token_file, not both")
        self.channel_snippet_map = {}
        self.profile = profile
        self._channel = None
        if service is None and client_json_file is None:
            raise ValueError("client_json_file is required unless a service is passed")
        if profile is None:
            self.youtube = service if service is not None else self.login(client_json_file, token_file)
        elif service is not None:
            self.youtube = service
            self._channel = profiles.verify(profile, service)
        else:
            self.youtube = self._login_profile(client_json_file, profile, new_login)

    def _login_profile(self, client_json_file, profile, new_login=False):
        """Log in to a profile's channel.

        The profile file is replaced whole, its channel and its login in one
        step, and only once the login's channel checks out: a login for
        another channel never replaces the saved one, and a failed or
        interrupted login leaves the profile as it was. A channel is recorded
        only for a new profile, or by youtube3 profiles add (new_login): never by a
        browser login that opened by itself because the saved one expired
        (#82). A saved login that is still valid is not rewritten.
        """
        new_profile = not profiles.profile_path(profile).exists()
        try:
            saved = profiles.read(profile)
        except profiles.ProfileError:
            if not new_login:
                raise
            saved = profiles.Saved(None, None, False)  # youtube3 profiles add repairs an unreadable profile
        credentials, source = credentials_from_info(
            client_json_file, saved.credentials, choose_account=True, browser=new_login
        )
        service = self._build(credentials)
        current = profiles.signed_in_channel(service)
        channel = profiles.match(profile, saved.channel, current, register=new_profile or new_login)
        if source != SAVED or saved.legacy:
            profiles.write(profile, channel, json.loads(credentials.to_json()))
        self._channel = current
        return service

    def signed_in_channel(self):
        """{"id", "title"} of the channel this client acts on (1 quota unit, then cached)."""
        if self._channel is None:
            self._channel = profiles.signed_in_channel(self.youtube)
        return self._channel

    def login(self, client_json_file, token_file=None, choose_account=False):
        if token_file is None:
            token_file = Path(client_json_file).parent / "token.json"
        return self._build(load_credentials(client_json_file, token_file, choose_account=choose_account))

    @staticmethod
    def _build(credentials):
        # The bundled discovery document is used; the file cache needs oauth2client.
        return build("youtube", "v3", credentials=credentials, cache_discovery=False)

    def list_channels(self, id):
        return self.youtube.channels().list(part="contentDetails", id=id).execute()

    def like_video(self, video_id):
        self.youtube.videos().rate(id=video_id, rating="like").execute()

    def update_snippet(self, video_id, video_snippet):
        update_snippet = {"id": video_id, "snippet": video_snippet}
        return self.youtube.videos().update(part="snippet", body=update_snippet).execute()

    def get_channel_snippet(self, channel_id):
        channel_snippet = None
        if channel_id in self.channel_snippet_map:
            channel_snippet = self.channel_snippet_map[channel_id]
        else:
            channel = self.get_channel(channel_id)
            if channel and channel.get("items") and "snippet" in channel["items"][0]:
                channel_snippet = channel["items"][0]["snippet"]
                self.channel_snippet_map[channel_id] = channel_snippet
        if not channel_snippet:
            raise ChannelNotFoundException(f"{channel_id} does not exist")
        return channel_snippet

    def get_channel(self, channel_id):
        return self.youtube.channels().list(id=channel_id, part="snippet").execute()

    def get_channel_name(self, channel_id):
        return self.get_channel_snippet(channel_id)["title"]

    def get_video(self, video_id):
        return self.youtube.videos().list(id=video_id, part="snippet").execute()

    def get_video_content_details(self, video_id):
        video_content_details = self.youtube.videos().list(
            id=video_id, part="contentDetails"
        ).execute()
        return video_content_details["items"][0]["contentDetails"]

    def upload_thumbnail(self, videoId, thumbnailUrl):
        """Set a video's custom thumbnail; thumbnailUrl is the path of a local PNG or JPEG."""
        return self.youtube.thumbnails().set(videoId=videoId, media_body=thumbnail_upload(thumbnailUrl)).execute()

    def upload_video(self, file, *, title, description="", category_id="22", tags=None,
                     privacy="private", made_for_kids=None, notify_subscribers=False,
                     retries=3, chunk_size=8 * 1024 * 1024, apply=False, progress=None,
                     default_language=None, default_audio_language=None, license=None, embeddable=None,
                     public_stats_viewable=None, contains_synthetic_media=None):
        """Preview a local video upload by default; apply uses one resumable session."""
        from .upload import plan_video_upload, apply_video_upload
        plan = plan_video_upload(self, file, title=title, description=description, category_id=category_id,
                                 tags=tags, privacy=privacy, made_for_kids=made_for_kids,
                                 notify_subscribers=notify_subscribers, retries=retries, chunk_size=chunk_size,
                                 default_language=default_language, default_audio_language=default_audio_language,
                                 license=license, embeddable=embeddable, public_stats_viewable=public_stats_viewable,
                                 contains_synthetic_media=contains_synthetic_media)
        return {"plan": plan, "applied": apply,
                "result": apply_video_upload(self, plan, progress=progress) if apply else None}

    def list_captions(self, video_id):
        """List caption identities/statuses on an owned video (50 units plus ownership lookup)."""
        from .captions import list_captions
        return list_captions(self, video_id)

    def upload_caption(self, video_id, file, *, language, name="", draft=False, apply=False):
        """Preview or explicitly upload one timed UTF-8 SRT/VTT track."""
        from .captions import plan_caption, apply_caption
        plan = plan_caption(self, video_id, file, language=language, name=name, draft=draft)
        return {"plan": plan, "applied": apply, "result": apply_caption(self, plan) if apply else None}

    def replace_caption(self, video_id, caption_id, file, *, draft=None, apply=False):
        """Preview or replace an explicit track; preserve its draft state by default."""
        from .captions import plan_caption, apply_caption
        plan = plan_caption(self, video_id, file, caption_id=caption_id, draft=draft)
        return {"plan": plan, "applied": apply, "result": apply_caption(self, plan) if apply else None}

    def create_playlist(self, title, *, description="", privacy="private", apply=False):
        """Preview an empty playlist; apply explicitly creates it and returns its resource.

        An insert is never automatically retried. After an uncertain error, inspect
        the channel before attempting another creation to avoid duplicates.
        """
        if not isinstance(title, str) or not title.strip():
            raise ValueError("Playlist title must be a non-empty string")
        if not isinstance(description, str):
            raise ValueError("Playlist description must be a string")
        if privacy not in ("private", "unlisted", "public"):
            raise ValueError("Playlist privacy must be private, unlisted or public")
        plan = {"channel": self.signed_in_channel(),
                "body": {"snippet": {"title": title, "description": description},
                         "status": {"privacyStatus": privacy}}}
        response = None
        if apply:
            response = self.youtube.playlists().insert(
                part="snippet,status", body=plan["body"]
            ).execute(num_retries=0)
        return {"plan": plan, "applied": apply, "response": response}

    def list_playlist_images(self, playlist_id):
        """List the playlist's image resources using the bundled discovery contract."""
        from .playlist_cover import list_playlist_images
        return list_playlist_images(self, playlist_id)

    def set_playlist_cover(self, playlist_id, image, *, apply=False):
        """Preview by default; explicitly apply a square local PNG/JPEG to the playlist cover."""
        from .playlist_cover import plan_playlist_cover, apply_playlist_cover
        plan = plan_playlist_cover(self, playlist_id, image)
        return {"plan": plan, "applied": apply,
                "response": apply_playlist_cover(self, plan) if apply else None}

    def get_video_snippet(self, video_id):
        video_info = self.get_video(video_id)
        return video_info["items"][0]["snippet"]

    def get_channel_id(self, videoId):
        video_snippet = self.get_video(videoId)
        if video_snippet and video_snippet.get("items") and "snippet" in video_snippet["items"][0]:
            return video_snippet["items"][0]["snippet"]["channelId"]
        raise ChannelNotFoundException(f"{videoId} has no channel")

    def get_subscriptions_channel_ids(self, nextPageToken=None):
        subscriptions = self.youtube.subscriptions().list(
            part="snippet,contentDetails", mine=True, maxResults=PAGE_SIZE, pageToken=nextPageToken
        ).execute()
        nextPageToken = subscriptions.get("nextPageToken", None)
        items = [
            {"id": item["snippet"]["resourceId"]["channelId"], "title": item["snippet"]["title"]}
            for item in subscriptions["items"]
        ]
        return items, nextPageToken

    def get_channels(self):
        return self.youtube.channels().list(part="contentDetails", mine=True).execute()

    @staticmethod
    def _uploads_resource(channels):
        try:
            item = channels["items"][0]
            playlist_id = item["contentDetails"]["relatedPlaylists"]["uploads"]
        except (KeyError, IndexError):
            raise ChannelNotFoundException("this channel has no uploads playlist") from None
        return item.get("id"), playlist_id

    def uploads_playlist(self):
        """The id of the uploads playlist of the channel this client acts on."""
        return self._uploads_resource(self.get_channels())[1]

    def resolve_uploads(self, channel=None):
        """Return (channel ID, uploads playlist ID) for an ID, @handle, or active channel."""
        criteria = _channel_filter(channel)
        if "mine" in criteria:
            channels = self.get_channels()
        elif "id" in criteria:
            channels = self.list_channels(criteria["id"])
        else:
            channels = self.youtube.channels().list(part="contentDetails", **criteria).execute()
        channel_id, playlist_id = self._uploads_resource(channels)
        if not channel_id or not playlist_id:
            raise ChannelNotFoundException("cannot resolve this channel's uploads")
        return channel_id, playlist_id

    def iterate_subscriptions_in_channel(self):
        items, nextPageToken = self.get_subscriptions_channel_ids()
        yield from items
        while nextPageToken:
            items, nextPageToken = self.get_subscriptions_channel_ids(nextPageToken)
            yield from items

    def liked_channel(self):
        channels = self.youtube.channels().list(part="snippet,contentDetails", mine=True).execute()
        try:
            return channels["items"][0]["contentDetails"]["relatedPlaylists"]["likes"]
        except (KeyError, IndexError):
            return None

    def iterate_liked_videos(self):
        """Yield a record per liked video, newest like first (youtube3.likes)."""
        for page in self.iterate_videos_in_playlist(LIKES_PLAYLIST):
            for item in page["items"]:
                yield liked_record(item)

    def iterate_channel_videos(self):
        """Yield a record per video uploaded to the channel this client acts on, newest first."""
        for item, details in self._iterate_upload_resources(self.uploads_playlist()):
            yield video_record(item, details)

    def _iterate_upload_resources(self, playlist):
        for page in self.iterate_videos_in_playlist(playlist):
            items = page["items"]
            try:
                video_ids = [item["contentDetails"]["videoId"] for item in items]
            except (KeyError, TypeError):
                raise ValueError("Invalid video ID in channel uploads") from None
            if any(not isinstance(video_id, str) or not video_id for video_id in video_ids):
                raise ValueError("Invalid video ID in channel uploads")
            details = self.video_details(video_ids)
            for item, video_id in zip(items, video_ids, strict=True):
                yield item, details.get(video_id)


    def playlist_snippet(self, playlistId):
        playlist_result = self.youtube.playlists().list(part="snippet", id=playlistId).execute()
        playlist_items = playlist_result["items"]
        if playlist_items:
            return playlist_items[0]["snippet"]
        return None

    def playlist_name(self, playlistId):
        playlist_snippet = self.playlist_snippet(playlistId=playlistId)
        if playlist_snippet:
            return playlist_snippet["localized"]["title"]
        return None

    def videos_in_playlist(self, playlistId, nextPageToken=None):
        return self.youtube.playlistItems().list(
            part="snippet,contentDetails",
            playlistId=playlistId,
            maxResults=PAGE_SIZE,
            pageToken=nextPageToken,
        ).execute()

    def video_details(self, video_ids):
        """One videos.list call for up to 50 ids: snippet, contentDetails, statistics, status.

        Returns the items keyed by video id.
        """
        if not video_ids:
            return {}
        result = self.youtube.videos().list(
            part="snippet,contentDetails,statistics,status", id=",".join(video_ids)
        ).execute()
        return {item["id"]: item for item in result.get("items", [])}

    def update_status(self, video_id, privacy_status):
        if privacy_status not in ["private", "unlisted", "public"]:
            raise ValueError("privacy_status must be private, unlisted or public")

        # The status part is replaced whole: send the current fields, or YouTube
        # resets embeddable, license, public stats and made-for-kids.
        current = self.youtube.videos().list(id=video_id, part="status").execute()["items"][0]["status"]
        status = writable(current, WRITABLE_STATUS)
        status["privacyStatus"] = privacy_status
        if privacy_status != "private":
            status.pop("publishAt", None)
        self.youtube.videos().update(part="status", body={"id": video_id, "status": status}).execute()

    def iterate_videos_in_playlist(self, playlistId, maxCount=None):
        """Yield the playlist one page at a time; at most maxCount pages when given."""
        # None, 0 and "0" all mean no limit, as 0 did before 2.0.0.
        max_pages = int(maxCount) if maxCount not in (None, "") else None
        if max_pages is not None and max_pages <= 0:
            max_pages = None
        videos = self.videos_in_playlist(playlistId)
        yield videos
        pages = 1
        while "nextPageToken" in videos and (max_pages is None or pages < max_pages):
            videos = self.videos_in_playlist(playlistId, videos["nextPageToken"])
            yield videos
            pages += 1

    def _items_in_range(self, playlistId, start, end):
        """The playlist items at positions start (inclusive) to end (exclusive)."""
        position = 0
        for page in self.iterate_videos_in_playlist(playlistId):
            for item in page["items"]:
                if position >= end:
                    return
                if position >= start:
                    yield item
                position += 1
            # Stop before the next page is fetched when the range ends here.
            if position >= end:
                return

    def delete_from_playlist(self, playlist_source, start, end, *, apply=True):
        """Remove positions start..end-1; with apply=False, only list them.

        Returns the video ids removed, or that would be.
        """
        # Collect first: deleting while paging would shift the positions.
        items = list(self._items_in_range(playlist_source, start, end))
        for item in items if apply else []:
            video_id = item["contentDetails"]["videoId"]
            logger.info("Removing video %s from %s", video_id, playlist_source)
            self.youtube.playlistItems().delete(id=item["id"]).execute()
            logger.info("Removed video %s from %s", video_id, playlist_source)
        return [item["contentDetails"]["videoId"] for item in items]

    def copy_to_playlist(self, playlist_source, playlist_target, start, end, *, apply=True):
        """Copy positions start..end-1 to another playlist; with apply=False, only list them.

        Returns the video ids copied, or that would be.
        """
        video_ids = []
        for item in self._items_in_range(playlist_source, start, end):
            video_id = item["contentDetails"]["videoId"]
            video_ids.append(video_id)
            if not apply:
                continue
            insert_snippet = {
                "snippet": {
                    "playlistId": playlist_target,
                    "resourceId": {"kind": "youtube#video", "videoId": video_id},
                }
            }
            self.youtube.playlistItems().insert(part="snippet", body=insert_snippet).execute()
            logger.info("Copied video %s from %s to %s", video_id, playlist_source, playlist_target)
        return video_ids

    def subscribe_channel(self, channelId):
        self.youtube.subscriptions().insert(
            part="snippet",
            body={"snippet": {"resourceId": {"channelId": channelId}}},
        ).execute()

    def verify_video(self, video_id, country="DE"):
        """True when the video exists and can be watched in the country."""
        try:
            videos = self.youtube.videos().list(id=video_id, part="contentDetails").execute()
        except HttpError:
            logger.exception("Could not look up video %s", video_id)
            return False
        video_items = videos.get("items")
        if not video_items or not video_items[0] or "contentDetails" not in video_items[0]:
            return False
        restriction = video_items[0]["contentDetails"].get("regionRestriction", {})
        if "allowed" in restriction and country not in restriction["allowed"]:
            return False
        return country not in restriction.get("blocked", [])
