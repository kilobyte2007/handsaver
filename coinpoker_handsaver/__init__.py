"""CoinPoker hand saver - Windows always-on edition.

Reads the plaintext JSON that the CoinPoker desktop client writes to its
Electron log and reconstructs complete hands for post-session review.
No OCR, no process-memory reading, no client modification.

This package is cross-platform at its core; Windows-only features (window
enumeration, system tray, auto-start) are imported lazily so the parser can
be tested anywhere.
"""

__version__ = "2.0.0"
