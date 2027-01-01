package protocol

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"
	"time"
)

func TestNormalizeServer(t *testing.T) {
	good := map[string]string{
		"192.0.2.212:9791":            "http://192.0.2.212:9791",
		" http://192.0.2.212:9791/ ":  "http://192.0.2.212:9791",
		"http://tower:9791/computers": "http://tower:9791",
		"https://stl.example.lan":     "https://stl.example.lan",
		"[fd00::1]:9791":              "http://[fd00::1]:9791",
	}
	for in, want := range good {
		got, err := NormalizeServer(in)
		if err != nil || got != want {
			t.Errorf("NormalizeServer(%q) = %q, %v; want %q", in, got, err, want)
		}
	}
	for _, bad := range []string{
		"", "ftp://x", "http://", "http://u:p@host", "http://host/packs", "http://host/?a=1",
		"http://host:0", "http://host:99999", "http://host#frag",
	} {
		if got, err := NormalizeServer(bad); err == nil {
			t.Errorf("NormalizeServer(%q) = %q, want an error", bad, got)
		}
	}
}

type recorded struct {
	method, path, auth, contentType, userAgent string
	body                                       map[string]any
}

func server(t *testing.T, handler func(w http.ResponseWriter, r *http.Request, seen recorded)) (*httptest.Server, *[]recorded) {
	t.Helper()
	var calls []recorded
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		seen := recorded{
			method: r.Method, path: r.URL.Path, auth: r.Header.Get("Authorization"),
			contentType: r.Header.Get("Content-Type"), userAgent: r.Header.Get("User-Agent"),
		}
		if data, _ := io.ReadAll(r.Body); len(data) > 0 {
			_ = json.Unmarshal(data, &seen.body)
		}
		calls = append(calls, seen)
		handler(w, r, seen)
	}))
	t.Cleanup(srv.Close)
	return srv, &calls
}

func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}

func TestHello(t *testing.T) {
	srv, _ := server(t, func(w http.ResponseWriter, r *http.Request, _ recorded) {
		writeJSON(w, 200, map[string]any{"service": "OmniChest 3D", "api": 1})
	})
	c, _ := New(srv.URL, "")
	if err := c.Hello(context.Background()); err != nil {
		t.Fatal(err)
	}

	other, _ := server(t, func(w http.ResponseWriter, r *http.Request, _ recorded) {
		writeJSON(w, 200, map[string]any{"service": "Something else", "api": 1})
	})
	c, _ = New(other.URL, "")
	if err := c.Hello(context.Background()); err == nil || !strings.Contains(err.Error(), "not OmniChest 3D") {
		t.Fatal(err)
	}

	old, _ := server(t, func(w http.ResponseWriter, r *http.Request, _ recorded) {
		writeJSON(w, 404, map[string]any{"detail": "Not Found"})
	})
	c, _ = New(old.URL, "")
	if err := c.Hello(context.Background()); err == nil || !strings.Contains(err.Error(), "up to date") {
		t.Fatal(err)
	}
}

func TestPairingFlow(t *testing.T) {
	polls := 0
	srv, calls := server(t, func(w http.ResponseWriter, r *http.Request, seen recorded) {
		switch seen.path {
		case "/api/helper/v1/pairings":
			writeJSON(w, 201, map[string]any{
				"device_code": "dc", "user_code": "BCDF-GHJK", "verification_path": "/computers",
				"expires_in": 600, "interval": 2,
			})
		case "/api/helper/v1/pairings/poll":
			polls++
			switch polls {
			case 1:
				writeJSON(w, 200, map[string]any{"status": "pending", "interval": 2, "expires_in": 590})
			case 2:
				writeJSON(w, 200, map[string]any{
					"status": "paired", "api_key": "omnichest_secret",
					"computer": map[string]any{"id": 4, "name": "DESKTOP-PC"},
					"user":     map[string]any{"id": 1, "display_name": "workbench", "role": "admin"},
				})
			default:
				writeJSON(w, 404, map[string]any{"detail": "This pairing has expired or does not exist. Start again."})
			}
		}
	})
	c, _ := New(srv.URL, "")
	ctx := context.Background()
	p, err := c.StartPairing(ctx, "DESKTOP-PC")
	if err != nil || p.UserCode != "BCDF-GHJK" || p.Interval != 2 {
		t.Fatal(p, err)
	}
	if (*calls)[0].body["computer_name"] != "DESKTOP-PC" || (*calls)[0].contentType != "application/json" {
		t.Error("the name goes in a JSON body")
	}
	if paired, err := c.PollPairing(ctx, p.DeviceCode); paired != nil || err != nil {
		t.Fatal("pending should be nil, nil", paired, err)
	}
	paired, err := c.PollPairing(ctx, p.DeviceCode)
	if err != nil || paired.APIKey != "omnichest_secret" || paired.Computer.Name != "DESKTOP-PC" || paired.User.DisplayName != "workbench" {
		t.Fatal(paired, err)
	}
	if _, err := c.PollPairing(ctx, p.DeviceCode); !errors.Is(err, ErrPairingGone) {
		t.Fatal(err)
	}
	for _, call := range *calls {
		if call.auth != "" {
			t.Error("pairing calls carry no key")
		}
		if !strings.HasPrefix(call.userAgent, "OmniChest3D-Helper/") {
			t.Error("user agent", call.userAgent)
		}
	}
}

func TestTheKeyIsSentAsABearerToken(t *testing.T) {
	srv, calls := server(t, func(w http.ResponseWriter, r *http.Request, _ recorded) {
		writeJSON(w, 200, map[string]any{
			"computer": map[string]any{"id": 4, "name": "DESKTOP-PC"},
			"user":     map[string]any{"id": 1, "display_name": "workbench", "role": "admin"},
			"server": map[string]any{"version": "0.0.1", "libraries": []any{
				map[string]any{"root": "/mnt/nas/stl_lib", "label": "stl_lib", "share": nil}}},
			"helper": map[string]any{"version": "0.0.1+abc", "built_at": "2026-11-24T08:00:00Z"},
		})
	})
	c, _ := New(srv.URL, "omnichest_secret")
	who, err := c.WhoAmI(context.Background())
	shipped := who.ShippedHelper()
	if err != nil || len(who.Libraries()) != 1 || who.Libraries()[0].Root != "/mnt/nas/stl_lib" || shipped.Version != "0.0.1+abc" {
		t.Fatal(who, err)
	}
	if !shipped.Time().Equal(time.Date(2026, 11, 24, 8, 0, 0, 0, time.UTC)) {
		t.Errorf("built at %v", shipped.Time())
	}
	if (*calls)[0].auth != "Bearer omnichest_secret" {
		t.Error((*calls)[0].auth)
	}
}

func TestOnlyThisAPIs401RejectsTheKey(t *testing.T) {
	srv, _ := server(t, func(w http.ResponseWriter, r *http.Request, _ recorded) {
		switch r.URL.Query().Get("kind") {
		default:
			w.Header().Set("WWW-Authenticate", "Bearer")
			writeJSON(w, 401, map[string]any{"detail": "A valid helper API key is required."})
		}
	})
	c, _ := New(srv.URL, "omnichest_old")
	_, err := c.WhoAmI(context.Background())
	var apiErr *APIError
	if !errors.As(err, &apiErr) || !apiErr.KeyRejected || apiErr.Status != 401 {
		t.Fatal(err)
	}

	proxy, _ := server(t, func(w http.ResponseWriter, r *http.Request, _ recorded) {
		w.Header().Set("WWW-Authenticate", `Basic realm="proxy"`)
		w.WriteHeader(401)
		_, _ = w.Write([]byte("<html>login</html>"))
	})
	c, _ = New(proxy.URL, "omnichest_old")
	_, err = c.WhoAmI(context.Background())
	if !errors.As(err, &apiErr) || apiErr.KeyRejected {
		t.Fatal("a 401 from something else must not reject the key", err)
	}
}

func TestRedirectsAreNeverFollowed(t *testing.T) {
	var elsewhereHit bool
	elsewhere, _ := server(t, func(w http.ResponseWriter, r *http.Request, seen recorded) {
		elsewhereHit = true
	})
	srv, _ := server(t, func(w http.ResponseWriter, r *http.Request, _ recorded) {
		http.Redirect(w, r, elsewhere.URL+"/steal", http.StatusTemporaryRedirect)
	})
	c, _ := New(srv.URL, "omnichest_secret")
	_, err := c.WhoAmI(context.Background())
	if !errors.Is(err, ErrRedirect) {
		t.Fatal(err)
	}
	if elsewhereHit {
		t.Fatal("the key went to another host")
	}
}

func TestEnvironmentProxiesAreIgnored(t *testing.T) {
	var proxied bool
	proxy, _ := server(t, func(w http.ResponseWriter, r *http.Request, _ recorded) {
		proxied = true
	})
	t.Setenv("HTTP_PROXY", proxy.URL)
	t.Setenv("http_proxy", proxy.URL)
	srv, _ := server(t, func(w http.ResponseWriter, r *http.Request, _ recorded) {
		writeJSON(w, 200, map[string]any{"service": "OmniChest 3D", "api": 1})
	})
	c, _ := New(srv.URL, "")
	if err := c.Hello(context.Background()); err != nil {
		t.Fatal(err)
	}
	if proxied {
		t.Fatal("the request went through the environment's proxy")
	}
}

func TestWaitAndReport(t *testing.T) {
	srv, calls := server(t, func(w http.ResponseWriter, r *http.Request, seen recorded) {
		switch {
		case seen.path == "/api/helper/v1/wait":
			writeJSON(w, 200, map[string]any{
				"requests": []any{map[string]any{
					"id": "r1", "kind": "open", "slicer": "prusaslicer",
					"model":        map[string]any{"id": 7, "pack_id": 3, "name": "Base 2.stl", "format": "stl", "technology": nil, "size_bytes": 10},
					"library_root": "/mnt/lib", "path": []string{"Anime", "Base 2.stl"},
					"requested_by": "workbench", "requested_at": "2026-09-17T12:00:00+00:00",
				}},
				"wait": 25,
			})
		case strings.HasSuffix(seen.path, "/r1/result"):
			w.WriteHeader(204)
		case strings.HasSuffix(seen.path, "/gone/result"):
			writeJSON(w, 404, map[string]any{"detail": "No such request"})
		case strings.HasSuffix(seen.path, "/twice/result"):
			writeJSON(w, 409, map[string]any{"detail": "already"})
		case seen.path == "/api/helper/v1/computer" && seen.method == "DELETE":
			w.WriteHeader(204)
		default:
			writeJSON(w, 503, map[string]any{"detail": "stopping"})
		}
	})
	c, _ := New(srv.URL, "omnichest_secret")
	ctx := context.Background()
	root := "/mnt/lib"
	answer, err := c.Wait(ctx, State{
		Helper:    HelperInfo{Version: "x", Platform: "windows", Kinds: []string{KindOpen}},
		Slicers:   []SlicerInfo{{ID: "prusaslicer", Name: "PrusaSlicer", Version: "2.9.6", Technologies: []string{"fdm"}, Formats: []string{"stl"}}},
		Libraries: []LibraryInfo{{Root: &root}},
	})
	if err != nil || len(answer.Requests) != 1 || answer.Requests[0].Model.Name != "Base 2.stl" || answer.Requests[0].LibraryRoot != "/mnt/lib" {
		t.Fatal(answer, err)
	}
	sent := (*calls)[0].body
	if sent["libraries"].([]any)[0].(map[string]any)["root"] != "/mnt/lib" || len(sent["slicers"].([]any)) != 1 {
		t.Error("state body", sent)
	}
	if err := c.Report(ctx, "r1", Result{OK: true}); err != nil {
		t.Fatal(err)
	}
	if body := (*calls)[1].body; body["ok"] != true || body["error"] != nil {
		t.Error("an ok result carries no error", body)
	}
	if err := c.Report(ctx, "gone", Failed(ErrNotFound, `\\tower\x.stl`)); err != nil {
		t.Error("a forgotten request is not worth retrying", err)
	}
	if err := c.Report(ctx, "twice", Result{OK: true}); err != nil {
		t.Error("an answered request is not worth retrying", err)
	}
	if err := c.Revoke(ctx); err != nil {
		t.Fatal(err)
	}
	_, err = c.LibrarySamples(ctx, "/mnt/lib")
	var apiErr *APIError
	if !errors.As(err, &apiErr) || apiErr.Status != 503 {
		t.Fatal(err)
	}
}

func TestRetryAfterIsRead(t *testing.T) {
	srv, _ := server(t, func(w http.ResponseWriter, r *http.Request, _ recorded) {
		w.Header().Set("Retry-After", "5")
		writeJSON(w, 503, map[string]any{"detail": "The server is stopping."})
	})
	c, _ := New(srv.URL, "k")
	_, err := c.Wait(context.Background(), State{})
	var apiErr *APIError
	if !errors.As(err, &apiErr) || apiErr.RetryAfter != 5*time.Second {
		t.Fatal(err)
	}
}

func TestHugeAnswersAreCut(t *testing.T) {
	srv, _ := server(t, func(w http.ResponseWriter, r *http.Request, _ recorded) {
		w.WriteHeader(200)
		_, _ = w.Write([]byte(`{"requests": ["` + strings.Repeat("x", 2<<20) + `"]}`))
	})
	c, _ := New(srv.URL, "k")
	if _, err := c.Wait(context.Background(), State{}); err == nil {
		t.Fatal("a body over the cap must not be read whole")
	}
}

func TestPrinters(t *testing.T) {
	srv, calls := server(t, func(w http.ResponseWriter, r *http.Request, _ recorded) {
		writeJSON(w, 200, map[string]any{
			"printers": []any{
				map[string]any{"id": 2, "name": "V-MiniON", "online": false, "summary": "Offline"},
				map[string]any{"id": 1, "name": "VCore 3 500", "online": true, "summary": "Printing 83% · nozzle 215/215 °C · bed 60/60 °C", "web_url": "http://core_3_wired.home/"},
			},
			"poll": 10,
		})
	})
	c, _ := New(srv.URL, "omnichest_secret")
	answer, err := c.Printers(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	want := Printers{Poll: 10, Printers: []Printer{
		{ID: 2, Name: "V-MiniON", Online: false, Summary: "Offline"},
		{ID: 1, Name: "VCore 3 500", Online: true, Summary: "Printing 83% · nozzle 215/215 °C · bed 60/60 °C", WebURL: "http://core_3_wired.home/"},
	}}
	if len(answer.Printers) != 2 || answer.Poll != want.Poll || answer.Printers[0] != want.Printers[0] || answer.Printers[1] != want.Printers[1] {
		t.Fatalf("%+v", answer)
	}
	if seen := (*calls)[0]; seen.method != "GET" || seen.path != "/api/helper/v1/printers" || seen.auth != "Bearer omnichest_secret" {
		t.Errorf("%+v", seen)
	}
	if len(answer.States) != 0 {
		t.Errorf("a server from before the states named %+v", answer.States)
	}

	old, _ := server(t, func(w http.ResponseWriter, r *http.Request, _ recorded) {
		writeJSON(w, 404, map[string]any{"detail": "Not Found"})
	})
	c, _ = New(old.URL, "omnichest_secret")
	if _, err := c.Printers(context.Background()); !errors.Is(err, ErrNotOffered) {
		t.Fatalf("a server older than the call: %v", err)
	}
}

func TestPageURLs(t *testing.T) {
	c, _ := New("192.0.2.212:9791", "")
	for got, want := range map[string]string{
		c.ComputersURL(): "http://192.0.2.212:9791/computers",
		c.PacksURL():     "http://192.0.2.212:9791/packs",
		c.ManualURL():    "http://192.0.2.212:9791/help",
	} {
		if got != want {
			t.Errorf("%s, want %s", got, want)
		}
	}
}

// The slicers ticked as tested on the Computers page, with every wait - none
// ticked is an empty list, and a server from before the ticks says
// nothing, which is nil.
func TestTheTestedSlicersAreReadFromAWaitAndAreNilFromAnOlderServer(t *testing.T) {
	var ticked, none, older WaitAnswer
	for body, into := range map[string]*WaitAnswer{
		`{"requests": [], "wait": 25, "tested_slicers": ["bambustudio", "prusaslicer"]}`: &ticked,
		`{"requests": [], "wait": 25, "tested_slicers": []}`:                             &none,
		`{"requests": [], "wait": 25}`:                                                   &older,
	} {
		if err := json.Unmarshal([]byte(body), into); err != nil {
			t.Fatal(err)
		}
	}
	if ticked.TestedSlicers == nil || len(*ticked.TestedSlicers) != 2 || (*ticked.TestedSlicers)[0] != "bambustudio" {
		t.Errorf("%v", ticked.TestedSlicers)
	}
	if none.TestedSlicers == nil || len(*none.TestedSlicers) != 0 {
		t.Errorf("none ticked is said, and is not nothing said: %v", none.TestedSlicers)
	}
	if older.TestedSlicers != nil {
		t.Errorf("%v", *older.TestedSlicers)
	}
}

// The helper the server offers, with every wait - one it offers none of
// is said, as null, and a server from before says nothing, which leaves
// whoami's.
func TestTheOfferedHelperIsReadFromAWait(t *testing.T) {
	var offered, none, older WaitAnswer
	for body, into := range map[string]*WaitAnswer{
		`{"requests": [], "helper": {"version": "0.1.3+abc", "built_at": "2026-11-24T08:00:00Z"}}`: &offered,
		`{"requests": [], "helper": null}`: &none,
		`{"requests": []}`:                 &older,
	} {
		if err := json.Unmarshal([]byte(body), into); err != nil {
			t.Fatal(err)
		}
	}
	if got, said := offered.OfferedHelper(); !said || got.Version != "0.1.3+abc" || got.Time().IsZero() {
		t.Errorf("%+v %v", got, said)
	}
	if got, said := none.OfferedHelper(); !said || got.Version != "" {
		t.Errorf("none offered is said: %+v %v", got, said)
	}
	if got, said := older.OfferedHelper(); said || got.Version != "" {
		t.Errorf("an older server said nothing: %+v %v", got, said)
	}
	if (Shipped{Version: "0.1.1+x", BuiltAt: "not a time"}).Time() != (time.Time{}) {
		t.Error("a time that is none")
	}
}

// The offered helper's size and hash, which a helper fetching its own update
// needs both of.
func TestAnOfferedHelperIsFetchableWithASizeAndAHash(t *testing.T) {
	var answer WaitAnswer
	sum := strings.Repeat("c3", 32)
	if err := json.Unmarshal([]byte(`{"helper": {"version": "0.1.4+abc", "built_at": "2026-11-29T15:57:00Z", `+
		`"size": 3744757, "sha256": "`+sum+`"}}`), &answer); err != nil {
		t.Fatal(err)
	}
	offered, _ := answer.OfferedHelper()
	if offered.Size != 3744757 || offered.SHA256 != sum || !offered.Fetchable() {
		t.Errorf("%+v", offered)
	}
	for _, unchecked := range []Shipped{
		{Version: "0.1.4+abc"}, // a server from before
		{Version: "0.1.4+abc", Size: 10},
		{Version: "0.1.4+abc", SHA256: sum},
		{Version: "0.1.4+abc", Size: 10, SHA256: "c3c3"},
		{Version: "0.1.4+abc", Size: 10, SHA256: strings.Repeat("zz", 32)},
		{Size: 10, SHA256: sum},
	} {
		if unchecked.Fetchable() {
			t.Errorf("%+v is fetchable", unchecked)
		}
	}
}

// The helper fetched with the key, for this helper's platform, and held to
// what the server offered before anything is made of it.
func TestAFetchedHelperIsTheOneOfferedOrRefused(t *testing.T) {
	zip := []byte("PK\x03\x04 the helper's app")
	digest := sha256.Sum256(zip)
	offered := Shipped{Version: "0.1.4+abc", Size: int64(len(zip)), SHA256: hex.EncodeToString(digest[:])}
	sent := zip
	srv, calls := server(t, func(w http.ResponseWriter, r *http.Request, _ recorded) {
		if r.URL.Path != "/api/helper/v1/download" {
			writeJSON(w, 404, map[string]any{"detail": "Not Found"})
			return
		}
		w.Header().Set("Content-Type", "application/zip")
		_, _ = w.Write(sent)
	})
	c, _ := New(srv.URL, "the-key")
	var got bytes.Buffer
	if err := c.FetchHelper(context.Background(), offered, &got); err != nil || !bytes.Equal(got.Bytes(), zip) {
		t.Fatalf("%v, %q", err, got.Bytes())
	}
	if call := (*calls)[0]; call.method != "GET" || call.auth != "Bearer the-key" || !strings.HasPrefix(call.userAgent, "OmniChest3D-Helper/") {
		t.Errorf("%+v", call)
	}
	// A hash in capitals is the same hash.
	upper := offered
	upper.SHA256 = strings.ToUpper(upper.SHA256)
	if err := c.FetchHelper(context.Background(), upper, io.Discard); err != nil {
		t.Error(err)
	}

	for name, body := range map[string][]byte{
		"another build":  []byte("PK\x03\x04 the helper's apq"),
		"shorter":        zip[:len(zip)-1],
		"longer":         append(append([]byte{}, zip...), 'x'),
		"nothing at all": nil,
	} {
		sent = body
		err := c.FetchHelper(context.Background(), offered, io.Discard)
		var wrong *NotOfferedError
		if !errors.Is(err, ErrNotTheOneOffered) || !errors.As(err, &wrong) || wrong.Why == "" {
			t.Errorf("%s: %v", name, err)
		}
	}
	// Nothing past the size is read: a server sending forever is cut off.
	sent = bytes.Repeat([]byte("x"), 1<<20)
	var kept bytes.Buffer
	if err := c.FetchHelper(context.Background(), offered, &kept); !errors.Is(err, ErrNotTheOneOffered) || kept.Len() > len(zip)+1 {
		t.Errorf("%v, %d bytes kept", err, kept.Len())
	}

	// One with nothing to check it by is never fetched.
	before := len(*calls)
	if err := c.FetchHelper(context.Background(), Shipped{Version: "0.1.4+abc"}, io.Discard); err == nil || len(*calls) != before {
		t.Errorf("fetched with nothing to check it by: %v", err)
	}
}

// The server's refusal is its own answer, and a redirect is never
// followed with the key.
func TestAFetchTheServerRefusesSaysWhy(t *testing.T) {
	offered := Shipped{Version: "0.1.4+abc", Size: 4, SHA256: strings.Repeat("00", 32)}
	srv, _ := server(t, func(w http.ResponseWriter, r *http.Request, _ recorded) {
		switch r.Header.Get("Authorization") {
		case "Bearer gone":
			w.Header().Set("WWW-Authenticate", "Bearer")
			writeJSON(w, 401, map[string]any{"detail": "A valid helper API key is required."})
		case "Bearer elsewhere":
			http.Redirect(w, r, "http://elsewhere.example/", http.StatusFound)
		default:
			writeJSON(w, 404, map[string]any{"detail": "This server has no helper built for Mac."})
		}
	})
	c, _ := New(srv.URL, "k")
	var api *APIError
	if err := c.FetchHelper(context.Background(), offered, io.Discard); !errors.As(err, &api) || api.Detail != "This server has no helper built for Mac." {
		t.Errorf("%v", err)
	}
	if err := c.WithKey("gone").FetchHelper(context.Background(), offered, io.Discard); !errors.As(err, &api) || !api.KeyRejected {
		t.Errorf("%v", err)
	}
	if err := c.WithKey("elsewhere").FetchHelper(context.Background(), offered, io.Discard); !errors.Is(err, ErrRedirect) {
		t.Errorf("%v", err)
	}
}

// A wait says when this helper was built, for the server's rule, and
// leaves it out when it was not stamped.
func TestAWaitSaysWhenThisHelperWasBuilt(t *testing.T) {
	body, _ := json.Marshal(State{Helper: HelperInfo{Version: "0.1.3+abc", BuiltAt: "2026-11-24T08:00:00Z"}})
	if !strings.Contains(string(body), `"built_at":"2026-11-24T08:00:00Z"`) {
		t.Error(string(body))
	}
	body, _ = json.Marshal(State{Helper: HelperInfo{Version: "dev"}})
	if strings.Contains(string(body), "built_at") {
		t.Error(string(body))
	}
}

// The server's libraries, as whoami and every wait name them. The one
// library a server from before the list named is not read.
func TestTheServersLibrariesAreReadFromTheList(t *testing.T) {
	var who WhoAmI
	if err := json.Unmarshal([]byte(`{"server": {"libraries": [`+
		`{"root": "/mnt/nas/stl_lib", "label": "stl_lib"}, {"root": "/mnt/models", "label": "Models"}]}}`), &who); err != nil {
		t.Fatal(err)
	}
	if got := who.Libraries(); len(got) != 2 || got[1] != (ServerLibrary{Root: "/mnt/models", Label: "Models"}) {
		t.Fatal(got)
	}
	var older WaitAnswer
	if err := json.Unmarshal([]byte(`{"requests": [], "wait": 25, "library_root": "/mnt/nas/stl_lib/"}`), &older); err != nil {
		t.Fatal(err)
	}
	if got := older.ServerLibraries(); got != nil {
		t.Fatal("a server's one library_root is no longer read", got)
	}
	// The share each library is on, null for none.
	var withShare WaitAnswer
	if err := json.Unmarshal([]byte(`{"libraries": [{"root": "/mnt/models", "label": "Models", "share": "smb://tower/Software"},`+
		`{"root": "/mnt/nas/stl_lib", "label": "stl_lib", "share": null}]}`), &withShare); err != nil {
		t.Fatal(err)
	}
	if got := withShare.ServerLibraries(); len(got) != 2 || got[0].Share != "smb://tower/Software" || got[1].Share != "" {
		t.Error(got)
	}
	if LastFolder(`D:\\Models\\`) != "Models" || LastFolder("/") != "/" {
		t.Error(LastFolder(`D:\\Models\\`), LastFolder("/"))
	}
}

func TestSamplesAreAskedForPerLibraryAndEveryFolderIsReported(t *testing.T) {
	var queries []string
	srv, calls := server(t, func(w http.ResponseWriter, r *http.Request, seen recorded) {
		switch {
		case strings.HasSuffix(seen.path, "/library/samples"):
			queries = append(queries, r.URL.Query().Get("root"))
			writeJSON(w, 200, map[string]any{"library_root": "/mnt/my models", "samples": [][]string{{"Cat", "Pack"}}})
		default:
			writeJSON(w, 200, map[string]any{"requests": []any{}, "wait": 25})
		}
	})
	c, _ := New(srv.URL, "omnichest_secret")
	ctx := context.Background()
	samples, err := c.LibrarySamples(ctx, "/mnt/my models")
	if err != nil || samples.Label != "my models" || len(samples.Samples) != 1 {
		t.Fatal(samples, err)
	}
	if len(queries) != 1 || queries[0] != "/mnt/my models" {
		t.Error("each library is asked for by its root", queries)
	}
	a, b := "/a", "/b"
	if _, err := c.Wait(ctx, State{Libraries: []LibraryInfo{{Root: &a}, {Root: &b}}}); err != nil {
		t.Fatal(err)
	}
	sent := (*calls)[1].body
	list := sent["libraries"].([]any)
	if _, legacy := sent["library"]; len(list) != 2 || list[1].(map[string]any)["root"] != "/b" || legacy {
		t.Error("every folder, and no one library for a server from before the list", sent)
	}
}

// TestTheDownloadFolderIsToldAskedAboutAndReported, and is absent from
// all three where the server names none.
func TestTheDownloadFolderIsToldAskedAboutAndReported(t *testing.T) {
	downloads := map[string]any{"root": "/mnt/nas/stl_dl", "share": "smb://tower/stl_dl"}
	var named any = downloads
	srv, calls := server(t, func(w http.ResponseWriter, r *http.Request, seen recorded) {
		switch {
		case strings.HasSuffix(seen.path, "/downloads/samples"):
			writeJSON(w, 200, map[string]any{"root": "/mnt/nas/stl_dl", "samples": [][]string{{"Avro Tool Box.zip"}}})
		case strings.HasSuffix(seen.path, "/whoami"):
			writeJSON(w, 200, map[string]any{"server": map[string]any{"downloads": named}})
		default:
			writeJSON(w, 200, map[string]any{"requests": []any{}, "wait": 25, "downloads": named})
		}
	})
	c, _ := New(srv.URL, "omnichest_secret")
	ctx := context.Background()
	want := Downloads{Root: "/mnt/nas/stl_dl", Share: "smb://tower/stl_dl"}
	who, err := c.WhoAmI(ctx)
	if err != nil || who.Server.Downloads == nil || *who.Server.Downloads != want {
		t.Errorf("whoami: %+v, %v", who.Server.Downloads, err)
	}
	samples, err := c.DownloadsSamples(ctx)
	if err != nil || samples.LibraryRoot != want.Root || len(samples.Samples) != 1 || samples.Samples[0][0] != "Avro Tool Box.zip" {
		t.Errorf("samples: %+v, %v", samples, err)
	}
	answer, err := c.Wait(ctx, State{Downloads: &LibraryInfo{Root: &want.Root}})
	if err != nil || answer.Downloads == nil || *answer.Downloads != want {
		t.Errorf("wait: %+v, %v", answer.Downloads, err)
	}
	if sent := (*calls)[2].body["downloads"]; sent.(map[string]any)["root"] != want.Root {
		t.Errorf("the wait said %v", sent)
	}

	named = nil
	who, _ = c.WhoAmI(ctx)
	answer, err = c.Wait(ctx, State{})
	if err != nil || who.Server.Downloads != nil || answer.Downloads != nil {
		t.Errorf("none named, yet %+v, %+v, %v", who.Server.Downloads, answer.Downloads, err)
	}
	if _, said := (*calls)[4].body["downloads"]; said {
		t.Error("a helper with no folder for it says nothing of it")
	}
}

func TestActivity(t *testing.T) {
	srv, calls := server(t, func(w http.ResponseWriter, r *http.Request, _ recorded) {
		writeJSON(w, 200, map[string]any{
			"tasks": []any{map[string]any{
				"kind": "thumbnail_backfill", "label": "Thumbnails · Models", "words": "Drawing thumbnails in Models",
				"library": "Models", "done": 6812, "total": 11231, "unit": "models", "share": 0.607,
				"time_left": "2 hours, 10 minutes", "line": "Drawing thumbnails in Models: 60%",
				"details": []string{"6,812 of 11,231 models", "2 hours, 10 minutes left based on the last 30 minutes of work"},
				"glance":  "Thumbnails · Models 60%", "page": "/admin/import?library=2",
			}, map[string]any{"kind": "reconcile", "words": "Matching the library to its folders", "share": nil}},
			"paused": []any{map[string]any{"kind": "library_import", "words": "Importing stl_lib is paused", "library": "stl_lib", "since": nil}},
			"finished": []any{map[string]any{
				"kind": "reconcile", "words": "Matching the library to its folders", "outcome": "failed",
				"at": "2026-11-18T07:00:00+00:00", "lines": []string{"The share is gone."},
				"line": "Matching the library to its folders failed", "page": "/admin/pipeline",
			}},
			"poll": 3,
		})
	})
	c, _ := New(srv.URL, "omnichest_secret")
	answer, err := c.Activity(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if answer.Poll != 3 || len(answer.Tasks) != 2 || len(answer.Paused) != 1 || len(answer.Finished) != 1 {
		t.Fatalf("%+v", answer)
	}
	task := answer.Tasks[0]
	if task.Line != "Drawing thumbnails in Models: 60%" || task.Glance != "Thumbnails · Models 60%" ||
		task.Page != "/admin/import?library=2" || len(task.Details) != 2 || task.Share == nil || *task.Share != 0.607 {
		t.Errorf("%+v", task)
	}
	if answer.Tasks[1].Share != nil || answer.Tasks[1].Line != "" {
		t.Errorf("a task of no known total, from an older server: %+v", answer.Tasks[1])
	}
	if f := answer.Finished[0]; f.Outcome != "failed" || f.At != "2026-11-18T07:00:00+00:00" || f.Lines[0] != "The share is gone." {
		t.Errorf("%+v", f)
	}
	if answer.Paused[0].Words != "Importing stl_lib is paused" {
		t.Errorf("%+v", answer.Paused)
	}
	if seen := (*calls)[0]; seen.method != "GET" || seen.path != "/api/helper/v1/activity" || seen.auth != "Bearer omnichest_secret" {
		t.Errorf("%+v", seen)
	}

	old, _ := server(t, func(w http.ResponseWriter, r *http.Request, _ recorded) {
		writeJSON(w, 404, map[string]any{"detail": "Not Found"})
	})
	c, _ = New(old.URL, "omnichest_secret")
	if _, err := c.Activity(context.Background()); !errors.Is(err, ErrNotOffered) {
		t.Fatalf("a server older than the call: %v", err)
	}
}

// TestATasksPageIsTheServersOwn: a task's page is a path the server
// sends, joined to the address the user typed, and nothing that could
// take the browser to another host.
func TestATasksPageIsTheServersOwn(t *testing.T) {
	c, _ := New("http://192.0.2.212:9791", "k")
	for path, want := range map[string]string{
		"/admin/import?library=2":              "http://192.0.2.212:9791/admin/import?library=2",
		"/admin/pipeline#thumbnail-job-status": "http://192.0.2.212:9791/admin/pipeline#thumbnail-job-status",
		"/admin/import/2/junk":                 "http://192.0.2.212:9791/admin/import/2/junk",
		"":                                     "",
		"admin/import":                         "",
		"//evil.example/x":                     "",
		"/\\evil.example/x":                    "",
		"http://evil.example/":                 "",
		"javascript:alert(1)":                  "",
		"/admin/import\n?x":                    "",
		"/admin/\x00":                          "",
	} {
		if got := c.PageURL(path); got != want {
			t.Errorf("PageURL(%q) = %q, want %q", path, got, want)
		}
	}
}

// TestAWaitCarriesTheActivityStampBothWays: the helper sends the stamp of
// what was running that its last wait answered, and reads the new one. It
// sends none before it has one, and a server from before the stamp sends
// none back.
func TestAWaitCarriesTheActivityStampBothWays(t *testing.T) {
	answers := []map[string]any{
		{"requests": []any{}, "wait": 25, "activity": "a1b2c3d4e5f60718"},
		{"requests": []any{}, "wait": 25},
	}
	srv, calls := server(t, func(w http.ResponseWriter, r *http.Request, seen recorded) {
		answer := answers[0]
		answers = answers[1:]
		writeJSON(w, 200, answer)
	})
	c, _ := New(srv.URL, "omnichest_secret")

	got, err := c.Wait(context.Background(), State{Helper: HelperInfo{Version: "x"}})
	if err != nil || got.Activity == nil || *got.Activity != "a1b2c3d4e5f60718" {
		t.Fatalf("%+v %v", got, err)
	}
	if _, sent := (*calls)[0].body["activity"]; sent {
		t.Error("a helper with no stamp yet sent one")
	}

	older, err := c.Wait(context.Background(), State{Helper: HelperInfo{Version: "x"}, Activity: "a1b2c3d4e5f60718"})
	if err != nil || older.Activity != nil {
		t.Fatalf("%+v %v", older, err)
	}
	if (*calls)[1].body["activity"] != "a1b2c3d4e5f60718" {
		t.Errorf("sent %v", (*calls)[1].body)
	}
}

// TestThePrintersAreAskedForByState: the states are asked for, and each
// printer says which it is in and its page in the tool.
func TestThePrintersAreAskedForByState(t *testing.T) {
	var query string
	srv, _ := server(t, func(w http.ResponseWriter, r *http.Request, _ recorded) {
		query = r.URL.RawQuery
		writeJSON(w, 200, map[string]any{
			"printers": []any{map[string]any{"id": 4, "name": "Saturn", "online": false, "summary": "", "web_url": nil,
				"state": "none", "page": "/printers/4"}},
			"states": []any{map[string]any{"key": "printing", "name": "Printing"}, map[string]any{"key": "none", "name": "No live status"}},
			"poll":   10,
		})
	})
	c, _ := New(srv.URL, "omnichest_secret")
	answer, err := c.Printers(context.Background())
	if err != nil || query != "states=1" {
		t.Fatalf("asked %q, %v", query, err)
	}
	if len(answer.States) != 2 || answer.States[1] != (PrinterState{Key: "none", Name: "No live status"}) {
		t.Errorf("%+v", answer.States)
	}
	if len(answer.Printers) != 1 || answer.Printers[0] != (Printer{ID: 4, Name: "Saturn", State: "none", Page: "/printers/4"}) {
		t.Errorf("%+v", answer.Printers)
	}
}

// TestThePrintFoldersAreToldAskedAboutAndReported, as the download folder
// is, by a root that needs escaping.
func TestThePrintFoldersAreToldAskedAboutAndReported(t *testing.T) {
	const root = "/mnt/nas/3D & Prints"
	named := []map[string]string{{"root": root, "label": "3D & Prints", "share": "smb://tower/Software"}}
	var asked string
	srv, calls := server(t, func(w http.ResponseWriter, r *http.Request, seen recorded) {
		switch {
		case strings.HasSuffix(seen.path, "/prints/samples"):
			asked = r.URL.Query().Get("root")
			writeJSON(w, 200, map[string]any{"root": root, "samples": [][]string{{"FDM", "rose.gcode"}}})
		case strings.HasSuffix(seen.path, "/whoami"):
			writeJSON(w, 200, map[string]any{"server": map[string]any{"prints": named}})
		default:
			writeJSON(w, 200, map[string]any{"requests": []any{}, "wait": 25, "prints": named})
		}
	})
	c, _ := New(srv.URL, "omnichest_secret")
	ctx := context.Background()
	want := ServerLibrary{Root: root, Label: "3D & Prints", Share: "smb://tower/Software"}
	if who, err := c.WhoAmI(ctx); err != nil || len(who.Server.Prints) != 1 || who.Server.Prints[0] != want {
		t.Errorf("whoami: %+v, %v", who.Server.Prints, err)
	}
	samples, err := c.PrintsSamples(ctx, root)
	if err != nil || asked != root || samples.LibraryRoot != root || len(samples.Samples) != 1 || samples.Samples[0][1] != "rose.gcode" {
		t.Errorf("asked about %q: %+v, %v", asked, samples, err)
	}
	value := root
	answer, err := c.Wait(ctx, State{Prints: []LibraryInfo{{Root: &value}}})
	if err != nil || len(answer.Prints) != 1 || answer.Prints[0] != want {
		t.Errorf("wait: %+v, %v", answer.Prints, err)
	}
	if sent := (*calls)[2].body["prints"].([]any); len(sent) != 1 || sent[0].(map[string]any)["root"] != root {
		t.Errorf("the wait said %v", sent)
	}
	if _, err := c.Wait(ctx, State{}); err != nil {
		t.Fatal(err)
	}
	if _, said := (*calls)[3].body["prints"]; said {
		t.Error("a helper with no print folder says nothing of them")
	}
}

// TestAReportIsOneEveryServerAccepts: a server before 0.2.3 refuses the
// whole report for a format of two words, for more than 32 formats and for
// none, so those go into the field it does not know.
func TestAReportIsOneEveryServerAccepts(t *testing.T) {
	many := []string{}
	for n := range 40 {
		many = append(many, fmt.Sprintf("f%d", n))
	}
	for _, c := range []struct{ formats, plain, more []string }{
		{[]string{"stl", "gcode.3mf", "gcode"}, []string{"stl", "gcode"}, []string{"gcode.3mf"}},
		{[]string{"stl"}, []string{"stl"}, nil},
		{many, many[:32], many[32:]},
		{[]string{"gcode.3mf"}, []string{"gcode3mf"}, []string{"gcode.3mf"}},
		{nil, nil, nil},
	} {
		if plain, more := PlainFormats(c.formats); !slices.Equal(plain, c.plain) || !slices.Equal(more, c.more) {
			t.Errorf("%q: %q and %q", c.formats, plain, more)
		}
	}
	raw, err := json.Marshal(SlicerInfo{ID: "a", Formats: []string{"stl"}})
	if err != nil || strings.Contains(string(raw), "more_formats") {
		t.Errorf("%s %v", raw, err)
	}
}
