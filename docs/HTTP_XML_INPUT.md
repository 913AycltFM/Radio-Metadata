# Generic HTTP XML Input

Radio Metadata can poll an HTTP or HTTPS endpoint that returns now-playing metadata as JSON or XML. This lets automation systems and syndication services expose metadata through a configurable generic connector without requiring a vendor-specific adapter.

## Configure an XML source

1. Open **Inputs** and choose **Add Input**.
2. Select **HTTP / HTTPS JSON or XML API (polling)**.
3. Enter the metadata endpoint URL.
4. Set **Response format** to **XML**.
5. Choose GET or POST and configure optional Bearer or Basic authentication and custom request headers.
6. Map the metadata fields to XML element paths.
7. Choose a poll interval and use **Test connection** before saving.

The endpoint must be reachable from the Radio Metadata server. Responses are limited to 256 KiB.

## Example XML

```xml
<?xml version="1.0" encoding="UTF-8"?>
<nowplaying>
  <song>
    <artist>Example Artist</artist>
    <title>Example Track</title>
    <album>Example Album</album>
    <duration>215</duration>
  </song>
</nowplaying>
```

Example field mapping:

```json
{
  "artist": "nowplaying/song/artist",
  "title": "nowplaying/song/title",
  "album": "nowplaying/song/album",
  "duration": "nowplaying/song/duration"
}
```

The first path component may include the document root or begin below it. XML namespace prefixes do not need to be included in paths; matching uses each element's local name. The mapped **title** field is required. Duration and listener count are converted to integers when possible.

## JSON remains supported

Set **Response format** to **JSON** to use dotted-path mapping, including nested paths such as `now_playing.song.title`. Leave optional mapping values blank to disable those fields; the required `title` path must remain non-empty. If a mapped title is not present, the connection test reports the configured path and available top-level JSON keys to help correct the mapping. HTTP GET/POST method selection, authentication, custom headers, polling, connection tests, song history, metadata rules, and enabled outputs work for both response formats.

## Security

- Use HTTPS when the endpoint is remote.
- Keep bearer tokens and Basic-auth credentials private.
- The endpoint must be trusted; custom headers are sent with each poll.
- The connector does not accept arbitrary local paths or write files.

## Live365 station status JSON

A Live365 station status endpoint may expose the current track as a nested object under `current-track`. For a response with `current-track.title`, `current-track.artist`, `current-track.art`, and `current-track.duration`, use this mapping:

```json
{
  "title": "current-track.title",
  "artist": "current-track.artist",
  "art": "current-track.art",
  "duration": "current-track.duration",
  "album": ""
}
```

The `album` path is intentionally blank when the response does not include album metadata. This mapping is based on the returned station-status JSON shape; it does not imply that every Live365 station endpoint or account exposes the same fields. Configure the documented station endpoint and verify it with **Test connection**.
