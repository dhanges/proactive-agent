import os


def match_owner(path: str, reference: str):
    """
    Give `path` the same owner as `reference`. The API container runs as
    root, so files it creates in a bind-mounted repo would otherwise be
    root-owned on the host and not editable by the user.
    """
    if os.geteuid() != 0:
        return
    try:
        st = os.stat(reference)
        os.chown(path, st.st_uid, st.st_gid)
    except OSError:
        pass
