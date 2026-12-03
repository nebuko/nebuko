"""Engine-routed credentials for repositories other than the project repo.

The token broker may return a ``credentials`` list (a 0600 map file, see
``NEBUKO_CREDENTIAL_MAP_FILE``). ``git`` and ``gh`` calls pick a token from it
per repository. Without a map nothing here changes behaviour.
"""
