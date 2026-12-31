// Taking this computer off a server's list, as plain Go so it is tested
// on Linux: removing the helper does it, and so does pairing with a
// different server, and both must ask the server that issued the key -
// never the address the helper is pointed at now, which a key is not
// sent to unless it issued it.
package app

import (
	"context"
	"errors"
	"log/slog"
	"time"

	"omnichest3d/helper/internal/config"
	"omnichest3d/helper/internal/protocol"
)

// RevokeWait is how long a revoke waits for the server. Someone is
// waiting on it - an uninstall, or a pairing about to start - and a
// server that has not answered by then counts as not reached.
const RevokeWait = 5 * time.Second

// Revocation is what asking the key's own server to forget this
// computer came to.
type Revocation struct {
	// Server is the address asked: the server that issued the key.
	Server string
	// Asked is false when there was no key, or no server, to ask.
	Asked bool
	// Err is why the server did not take this computer off its list;
	// nil when it did.
	Err error
}

// StillListed says this computer may still be on that server's list
// with a key that works, which the person is told so they can revoke it
// on the Computers page. Not when the server no longer accepts the key - it
// was revoked there already, or the account was disabled - since then
// nothing can use it; and a 401 from something else in the way does not
// say that (protocol.APIError.KeyRejected).
func (r Revocation) StillListed() bool {
	if !r.Asked || r.Err == nil {
		return false
	}
	var apiErr *protocol.APIError
	return !errors.As(r.Err, &apiErr) || !apiErr.KeyRejected
}

// RevokeKey asks the server that issued `key` to forget this computer
// (`DELETE /api/helper/v1/computer`), waiting at most `wait`. `cfg` is
// the config the key was saved under: its KeyServer, or its Server when
// that was not recorded (config.KeyIssuer).
func RevokeKey(cfg config.Config, key string, wait time.Duration) Revocation {
	r := Revocation{Server: config.KeyIssuer(cfg)}
	if key == "" || r.Server == "" {
		return r
	}
	r.Asked = true
	client, err := protocol.New(r.Server, key)
	if err != nil {
		r.Err = err
		return r
	}
	ctx, cancel := context.WithTimeout(context.Background(), wait)
	defer cancel()
	r.Err = client.Revoke(ctx)
	return r
}

// RevokeOnRemoval is the uninstall's step: it asks the server that issued the
// key to forget this computer, and says whether it is off that server's list.
// The server that ISSUED it, not the address in the config: the two differ
// after "Change server address…" was told the same server and it was not, and
// the key is never sent to a server that did not issue it. A server that no
// longer accepts the key has nothing left to revoke.
//
// Moved here from main_windows.go when the program logic was split from
// Windows: every platform's removal does it.
func RevokeOnRemoval(store *config.Store, logger *slog.Logger) bool {
	cfg, err := store.Load()
	if err != nil {
		return false
	}
	r := RevokeKey(cfg, store.Key(), RevokeWait)
	switch {
	case !r.Asked:
		return false
	case r.Err == nil:
		logger.Info("this computer was revoked on the server", "server", r.Server)
	case r.StillListed():
		logger.Warn("this computer could not be revoked on the server", "server", r.Server, "error", r.Err)
		return false
	default:
		logger.Info("the server no longer accepted this computer's key", "server", r.Server, "error", r.Err)
	}
	return true
}
