package app

import (
	"net"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
	"time"

	"omnichest3d/helper/internal/config"
)

// Pairing with a different server left this computer listed on the old
// one, its key still working. Revoking is what the uninstall did
// already; these are the rules both now share.

// server is a fake OmniChest 3D that records what reaches it and
// answers DELETE /computer as `answer` says.
type server struct {
	*httptest.Server
	mu    sync.Mutex
	asked []string
}

func newServer(t *testing.T, answer http.HandlerFunc) *server {
	t.Helper()
	s := &server{}
	s.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		s.mu.Lock()
		s.asked = append(s.asked, r.Method+" "+r.URL.Path+" "+r.Header.Get("Authorization"))
		s.mu.Unlock()
		answer(w, r)
	}))
	t.Cleanup(s.Close)
	return s
}

func (s *server) requests() []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]string{}, s.asked...)
}

func revoked(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusNoContent) }

// keyRefused is this API's own 401: the key matches no computer there.
func keyRefused(w http.ResponseWriter, _ *http.Request) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("WWW-Authenticate", "Bearer")
	w.WriteHeader(http.StatusUnauthorized)
	_, _ = w.Write([]byte(`{"detail":"A valid helper API key is required."}`))
}

func TestTheKeyIsRevokedOnTheServerThatIssuedItAndSentNowhereElse(t *testing.T) {
	// After Cancel on "Is this the same OmniChest 3D at a new address?"
	// the helper points at the new server, and the key belongs to the old
	// one. The new server must not even see the key.
	old := newServer(t, revoked)
	now := newServer(t, revoked)

	r := RevokeKey(config.Config{Server: now.URL, KeyServer: old.URL}, "omnichest_secret", time.Second)

	if !r.Asked || r.Err != nil || r.StillListed() {
		t.Fatalf("got %+v, want revoked", r)
	}
	if r.Server != old.URL {
		t.Errorf("asked %q, want the key's server %q", r.Server, old.URL)
	}
	if got := old.requests(); len(got) != 1 || got[0] != "DELETE /api/helper/v1/computer Bearer omnichest_secret" {
		t.Errorf("the key's server got %q", got)
	}
	if got := now.requests(); len(got) != 0 {
		t.Errorf("the new server got %q", got)
	}
}

func TestAKeyWhoseServerWasNotRecordedIsRevokedWhereTheHelperPoints(t *testing.T) {
	// A config from before key_server existed: the key can only have
	// come from the server still in the file.
	here := newServer(t, revoked)

	r := RevokeKey(config.Config{Server: here.URL}, "omnichest_secret", time.Second)

	if !r.Asked || r.Err != nil || len(here.requests()) != 1 {
		t.Fatalf("got %+v and %q", r, here.requests())
	}
}

func TestWithNoKeyNobodyIsAsked(t *testing.T) {
	here := newServer(t, revoked)

	r := RevokeKey(config.Config{Server: here.URL, KeyServer: here.URL}, "", time.Second)

	if r.Asked || r.StillListed() || len(here.requests()) != 0 {
		t.Fatalf("got %+v and %q", r, here.requests())
	}
}

func TestAServerThatCannotBeReachedLeavesTheComputerListedThere(t *testing.T) {
	// Nothing listens on a port just closed: refused at once.
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	closed := "http://" + listener.Addr().String()
	_ = listener.Close()

	r := RevokeKey(config.Config{Server: "http://192.0.2.1:9791", KeyServer: closed}, "omnichest_secret", time.Second)

	if !r.Asked || r.Err == nil || !r.StillListed() {
		t.Fatalf("got %+v, want still listed", r)
	}
}

func TestAServerThatDoesNotAnswerInTimeLeavesTheComputerListedThere(t *testing.T) {
	release := make(chan struct{})
	slow := newServer(t, func(w http.ResponseWriter, r *http.Request) {
		select {
		case <-release:
		case <-r.Context().Done():
		}
	})
	defer close(release)

	started := time.Now()
	r := RevokeKey(config.Config{Server: slow.URL, KeyServer: slow.URL}, "omnichest_secret", 100*time.Millisecond)

	if !r.StillListed() {
		t.Fatalf("got %+v, want still listed", r)
	}
	if waited := time.Since(started); waited > 5*time.Second {
		t.Errorf("waited %v for a 100 ms limit", waited)
	}
}

func TestAKeyTheServerNoLongerAcceptsIsNotStillListed(t *testing.T) {
	// Revoked on the Computers page already, or the account disabled: nothing
	// can use that key, so there is nothing to tell the person to do.
	refusing := newServer(t, keyRefused)

	r := RevokeKey(config.Config{Server: refusing.URL, KeyServer: refusing.URL}, "omnichest_secret", time.Second)

	if !r.Asked || r.Err == nil || r.StillListed() {
		t.Fatalf("got %+v, want a refused key that is not listed", r)
	}
}

func TestAnAnswerThatIsNotThisAPIsOwnStillCountsAsListed(t *testing.T) {
	// A 401 from a proxy in the way, or a server error, says nothing
	// about the key: the computer may well still be listed.
	answers := map[string]http.HandlerFunc{
		"a 401 from something in the way": func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(http.StatusUnauthorized)
		},
		"a server error": func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(http.StatusInternalServerError)
		},
	}
	for name, answer := range answers {
		s := newServer(t, answer)
		if r := RevokeKey(config.Config{Server: s.URL, KeyServer: s.URL}, "omnichest_secret", time.Second); !r.StillListed() {
			t.Errorf("%s: got %+v, want still listed", name, r)
		}
	}
}
