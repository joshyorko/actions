## Historical: Working with Files in Chat Actions

This guide is retained for historical API examples. Its legacy editor setup,
vendor configuration and production storage claims are not part of the current
Actions Runtime. Current configuration and security limits are documented in
the [chat attachment contract](../../../docs/skills/provenance-observability.md#chat-attachments).

The `actions.chat` module provides functionality to attach and retrieve files during chat interactions.

### Why These APIs Are Needed

Local `file://` storage shares one configured directory across all invocations
and does not isolate threads. Remote thread isolation and authorization depend
on a separately configured attachment service; the SDK context header is not
authorization, and this repository does not provide that service.

### Available Functions

The module provides several functions to work with files:

1. **Attaching Files**:

   ```python
   from actions.chat import attach_file, attach_file_content, attach_json, attach_text

   # Attach an existing file
   attach_file("/full/path/to/file.txt")

   # Attach raw content
   attach_file_content("myfile.txt", b"raw content", "text/plain")

   # Attach JSON data
   attach_json("data.json", {"key": "value"})

   # Attach text content
   attach_text("note.txt", "This is a text note")
   ```

2. **Retrieving Files**:

   ```python
   from actions.chat import get_file, get_file_content, get_json, get_text

   # Get file as Path object
   # Note: under the scenes this will `get_file_content`, create a temp file and return a Path object for the temporary file.
   file_path = get_file("myfile.txt")

   # Get raw content
   content = get_file_content("myfile.txt")

   # Get JSON data
   data = get_json("data.json")

   # Get text content
   text = get_text("note.txt")
   ```

`IMPORTANT`: When running in the cloud, all interactions will pass the data through network calls (and as such may fail due to network issues).

`NOTE`: If the file is not found, an exception will be raised.

`NOTE`: The name of the file will be the name of the file in the chat. It must only have valid characters for a filename
and may not contain any path separators (like `/`, `\`, `:`, `*`, `?`, `"`, `<`, `>`, `|`).

### Usage Example

Here's a complete example showing how to make an action that can add data and retrieve it later:

```python
from actions import action, Response
from actions.chat import get_json, attach_json


@action
def add_note(note: str) -> Response[bool]:
    """
    Add a note.

    Args:
        note: The note to add.

    Returns:
        A boolean indicating whether the note was added successfully.
    """

    try:
        notes = get_json("notes.json")
    except Exception:
        notes = []

    notes.append(note)
    attach_json("notes.json", notes)

    return Response(True)


@action
def get_notes(search: str="") -> Response[list[str]]:
    """
    Get the notes previously added.

    Args:
        search: The search query to filter the notes.

    Returns:
        The notes which were found.
    """

    try:
        notes = get_json("notes.json")
    except Exception:
        notes = []

    if search:
        notes = [note for note in notes if search.lower() in note.lower()]

    return Response(notes)
```

### File Storage Location

The storage location for files depends on the environment and how the action is being run:

1. **Local development**:
   Set `ACTIONS_FILE_MANAGEMENT_URL` to an explicit local URI:

   ```
   file://<path-to-action-package>/devdata/chat-files
   ```

2. **Remote service**:
   Configure `ACTIONS_FILE_MANAGEMENT_URL` to an independently operated HTTPS
   service implementing the SDK thread-file protocol. The deprecated
   `SEMA4AI_FILE_MANAGEMENT_URL` and `FILE_MANAGEMENT_URL` environment names
   remain fallbacks for existing clients. The SDK does not establish server-side
   authorization or guarantee that a chat UI will show uploaded files.
