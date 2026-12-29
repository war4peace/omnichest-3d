#!/bin/sh
# The command as typed in the container's console, or with `docker exec`:
# `omnichest3d user password NAME`.
#
# A console is root's, and knows nothing of what the entrypoint set for the
# server. So the command goes through the entrypoint too: it runs as the
# user the tool runs as, leaving no file of root's in the app data, and it
# finds the database where the server does, /database included.
exec omnichest3d-entrypoint /opt/omnichest3d/bin/omnichest3d "$@"
