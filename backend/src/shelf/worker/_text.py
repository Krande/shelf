"""Making text that came out of a document storable."""

from __future__ import annotations

import re

_SURROGATE_RE = re.compile("[\ud800-\udfff]")


def storable_text(text: str) -> str:
    """``text`` as Postgres accepts it, in a TEXT and a JSONB column alike.

    * NUL is dropped.
    * Two surrogate halves in a row become the character they encode; a
      half on its own becomes U+FFFD. A PDF font's character map can hold
      either, and neither can be encoded as UTF-8.

    Everything else is kept as it is. One lost character makes one
    U+FFFD, so it weighs in ``services.pdf_quality`` exactly like the
    ones the PDF parser itself reports as unreadable.
    """
    text = text.replace("\x00", "")
    if _SURROGATE_RE.search(text) is None:
        return text
    return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
