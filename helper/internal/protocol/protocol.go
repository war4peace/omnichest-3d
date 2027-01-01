// Package protocol is the helper's side of OmniChest 3D's JSON API, v1
// (architecture.md, "Client computers and API keys" and "The helper
// relay"): pairing, the long poll, results, and the few calls around them,
// printer status among them.
//
// The key is a bearer token, so this client makes sure it only ever goes
// to the server the user typed in: redirects are refused, and proxy
// settings from the environment are ignored.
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
	"net"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"

	"omnichest3d/helper/internal/buildinfo"
)

const (
	apiPrefix = "/api/helper/v1"
	// ServiceName is what hello answers on an OmniChest 3D server.
	ServiceName = "OmniChest 3D"
	// APIVersion is the protocol this helper speaks.
	APIVersion = 1

	maxBody      = 1 << 20
	shortTimeout = 10 * time.Second
	waitTimeout  = 60 * time.Second
	// fetchTimeout is a whole download of the helper itself: the Mac's
	// zip is 4 MB, a second on the network the server is on.
	fetchTimeout  = 5 * time.Minute
	waitPath      = apiPrefix + "/wait"
	computersPath = "/computers"
	packsPath     = "/packs"
	manualPath    = "/help"
)

// Kinds of request this helper handles.
const (
	KindOpen     = "open"
	KindIdentify = "identify"
	// KindOpenFolder shows a pack's folder in Explorer: the pack page's
	// Open folder button.
	KindOpenFolder = "open_folder"
	// KindOpenModels opens the models ticked on a pack page in one
	// slicer, with ONE launch carrying every path.
	KindOpenModels = "open_models"
	// KindShowFile shows a model's file in Explorer, selected in its
	// folder: the Its folder entry of a model's Open… menu.
	KindShowFile = "show_file"
	// KindOpenDownloads shows the server's download folder in Explorer:
	// the Import page's Open download folder. It names the folder by the
	// server's root for it and nothing inside it.
	KindOpenDownloads = "open_downloads"
	// KindShowPrint shows a print's file in Explorer, selected in its
	// folder: a print's Open folder. Its root is a library's or a print
	// folder's.
	KindShowPrint = "show_print"
	// KindOpenSliced opens a file that is already sliced for a printer: the
	// Open... menu of the Sliced files tab and of a print. Its file is in a
	// library or in a print folder.
	KindOpenSliced = "open_sliced"
	// KindOpenDocument opens a document of a library in the default program
	// of this computer: Open on the Documents tab. The server names no
	// program.
	KindOpenDocument = "open_document"
)

// Result error codes the server understands.
const (
	ErrNotMapped = "not_mapped"
	ErrNotFound  = "not_found"
	// ErrShareClosed is a library whose share is not open on this
	// computer, which the helper offers to open; an old server keeps it as
	// "other".
	ErrShareClosed       = "share_closed"
	ErrUnknownSlicer     = "unknown_slicer"
	ErrUnsupportedFormat = "unsupported_format"
	ErrLaunchFailed      = "launch_failed"
	ErrUnsupported       = "unsupported"
	ErrOther             = "other"
)

// ErrPairingGone means the pairing expired, was already collected, or
// never existed: the helper has to start again.
var ErrPairingGone = errors.New("the pairing has expired or does not exist")

// ErrNotOffered means the server does not know the call at all: it is
// older than this helper.
var ErrNotOffered = errors.New("the server does not offer this")

// ErrRedirect means the server answered with a redirect, which this
// client never follows: the key must not go anywhere else.
var ErrRedirect = errors.New("the server answered with a redirect")

// APIError is any answer other than the one expected.
type APIError struct {
	Status     int
	Detail     string
	RetryAfter time.Duration
	// KeyRejected is true only for this API's own 401 (JSON, with
	// WWW-Authenticate: Bearer) - never for a 401 from something else in
	// the way, which must not make the helper throw its key away.
	KeyRejected bool
}

func (e *APIError) Error() string {
	if e.Detail != "" {
		return fmt.Sprintf("the server answered %d: %s", e.Status, e.Detail)
	}
	return fmt.Sprintf("the server answered %d", e.Status)
}

// NormalizeServer turns what a user typed into a base URL: a scheme
// (http if none was given), a host and an optional port, and nothing
// else.
func NormalizeServer(raw string) (string, error) {
	s := strings.TrimSpace(raw)
	if s == "" {
		return "", errors.New("type the address of the OmniChest 3D server")
	}
	if !strings.Contains(s, "://") {
		s = "http://" + s
	}
	u, err := url.Parse(s)
	if err != nil {
		return "", fmt.Errorf("that is not an address: %v", err)
	}
	if u.Scheme != "http" && u.Scheme != "https" {
		return "", errors.New("the address must start with http:// or https://")
	}
	if u.Host == "" || u.Hostname() == "" {
		return "", errors.New("the address needs a host name or IP address")
	}
	if u.User != nil || u.RawQuery != "" || u.Fragment != "" {
		return "", errors.New("type only the server's address, such as 192.168.1.10:9791")
	}
	if p := strings.TrimRight(u.Path, "/"); p != "" && p != computersPath {
		return "", errors.New("type only the server's address, without a path")
	}
	if port := u.Port(); port != "" {
		if n, err := strconv.Atoi(port); err != nil || n < 1 || n > 65535 {
			return "", errors.New("the port must be a number from 1 to 65535")
		}
	}
	return u.Scheme + "://" + u.Host, nil
}

// Client talks to one server, with or without a key.
type Client struct {
	base  string
	key   string
	short *http.Client
	long  *http.Client
}

func newHTTP(timeout time.Duration) *http.Client {
	transport := &http.Transport{
		// Never an environment proxy: the key goes to the server typed in.
		Proxy: nil,
		DialContext: (&net.Dialer{
			Timeout:   10 * time.Second,
			KeepAlive: 30 * time.Second,
		}).DialContext,
		MaxIdleConns:          4,
		IdleConnTimeout:       90 * time.Second,
		TLSHandshakeTimeout:   10 * time.Second,
		ResponseHeaderTimeout: timeout,
	}
	return &http.Client{
		Transport: transport,
		Timeout:   timeout,
		CheckRedirect: func(*http.Request, []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}
}

// New returns a client for base, which must already be normalized.
func New(base, key string) (*Client, error) {
	normalized, err := NormalizeServer(base)
	if err != nil {
		return nil, err
	}
	return &Client{base: normalized, key: key, short: newHTTP(shortTimeout), long: newHTTP(waitTimeout)}, nil
}

// WithKey is the same server with another key.
func (c *Client) WithKey(key string) *Client {
	copied := *c
	copied.key = key
	return &copied
}

// Base is the server's base URL.
func (c *Client) Base() string { return c.base }

// HasKey reports whether the client carries a key.
func (c *Client) HasKey() bool { return c.key != "" }

// The server's pages the helper opens in a browser, each built from the
// configured address alone.

// ComputersURL is the Computers page, where a pairing is confirmed and the
// helper is downloaded.
func (c *Client) ComputersURL() string { return c.base + computersPath }

// PacksURL is the pack list, the front of OmniChest 3D.
func (c *Client) PacksURL() string { return c.base + packsPath }

// ManualURL is the contents of the manual, which the server shows to
// everybody, signed in or not (webui/routes_help.py). A server from
// before 0.2.2 has no such page and says so.
func (c *Client) ManualURL() string { return c.base + manualPath }

func (c *Client) do(ctx context.Context, client *http.Client, method, path string, body, out any, want ...int) (*http.Response, error) {
	var reader io.Reader
	if body != nil {
		encoded, err := json.Marshal(body)
		if err != nil {
			return nil, err
		}
		reader = bytes.NewReader(encoded)
	}
	req, err := http.NewRequestWithContext(ctx, method, c.base+path, reader)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Accept", "application/json")
	req.Header.Set("User-Agent", buildinfo.UserAgent())
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	if c.key != "" {
		req.Header.Set("Authorization", "Bearer "+c.key)
	}
	resp, err := client.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	data, err := io.ReadAll(io.LimitReader(resp.Body, maxBody))
	if err != nil {
		return resp, err
	}
	if resp.StatusCode >= 300 && resp.StatusCode < 400 {
		return resp, ErrRedirect
	}
	for _, status := range want {
		if resp.StatusCode == status {
			if out != nil && len(data) > 0 {
				if err := json.Unmarshal(data, out); err != nil {
					return resp, fmt.Errorf("the server's answer could not be read: %v", err)
				}
			}
			return resp, nil
		}
	}
	return resp, apiError(resp, data)
}

func apiError(resp *http.Response, data []byte) *APIError {
	e := &APIError{Status: resp.StatusCode}
	var parsed struct {
		Detail any `json:"detail"`
	}
	jsonBody := json.Unmarshal(data, &parsed) == nil
	if s, ok := parsed.Detail.(string); ok {
		e.Detail = s
	}
	if resp.StatusCode == http.StatusUnauthorized && jsonBody &&
		strings.EqualFold(strings.TrimSpace(resp.Header.Get("WWW-Authenticate")), "Bearer") {
		e.KeyRejected = true
	}
	if seconds, err := strconv.Atoi(resp.Header.Get("Retry-After")); err == nil && seconds > 0 {
		e.RetryAfter = time.Duration(seconds) * time.Second
	}
	return e
}

// --- the calls -----------------------------------------------------------

type helloAnswer struct {
	Service string `json:"service"`
	API     int    `json:"api"`
}

// Hello checks that the address is an OmniChest 3D server this helper
// can talk to.
func (c *Client) Hello(ctx context.Context) error {
	var answer helloAnswer
	if _, err := c.do(ctx, c.short, http.MethodGet, apiPrefix+"/hello", nil, &answer, http.StatusOK); err != nil {
		var apiErr *APIError
		if errors.As(err, &apiErr) && apiErr.Status == http.StatusNotFound {
			return errors.New("that server does not know this helper - is it OmniChest 3D, and up to date?")
		}
		return err
	}
	if answer.Service != ServiceName {
		return errors.New("that address answered, but it is not OmniChest 3D")
	}
	if answer.API != APIVersion {
		return fmt.Errorf("that server speaks helper protocol %d; this helper speaks %d - download the helper from its Computers page", answer.API, APIVersion)
	}
	return nil
}

// Pairing is a started pairing.
type Pairing struct {
	DeviceCode       string `json:"device_code"`
	UserCode         string `json:"user_code"`
	VerificationPath string `json:"verification_path"`
	ExpiresIn        int    `json:"expires_in"`
	Interval         int    `json:"interval"`
}

// StartPairing asks for a pairing code for this computer.
func (c *Client) StartPairing(ctx context.Context, computerName string) (Pairing, error) {
	var p Pairing
	_, err := c.do(ctx, c.short, http.MethodPost, apiPrefix+"/pairings",
		map[string]string{"computer_name": computerName}, &p, http.StatusCreated)
	if err == nil && (p.DeviceCode == "" || p.UserCode == "") {
		err = errors.New("the server's pairing answer was incomplete")
	}
	if p.Interval < 1 {
		p.Interval = 2
	}
	return p, err
}

// Computer is a paired computer as the server names it.
type Computer struct {
	ID   int    `json:"id"`
	Name string `json:"name"`
}

// User is the account a key belongs to.
type User struct {
	ID          int    `json:"id"`
	DisplayName string `json:"display_name"`
	Role        string `json:"role"`
}

// Paired is the answer that hands the key over.
type Paired struct {
	Status   string   `json:"status"`
	APIKey   string   `json:"api_key"`
	Computer Computer `json:"computer"`
	User     User     `json:"user"`
}

// PollPairing asks whether the pairing was approved. It returns nil and
// no error while it is still pending, and ErrPairingGone once it is not
// there any more.
func (c *Client) PollPairing(ctx context.Context, deviceCode string) (*Paired, error) {
	var answer Paired
	resp, err := c.do(ctx, c.short, http.MethodPost, apiPrefix+"/pairings/poll",
		map[string]string{"device_code": deviceCode}, &answer, http.StatusOK)
	if err != nil {
		if resp != nil && resp.StatusCode == http.StatusNotFound {
			return nil, ErrPairingGone
		}
		return nil, err
	}
	switch answer.Status {
	case "pending":
		return nil, nil
	case "paired":
		if answer.APIKey == "" {
			return nil, errors.New("the server approved the pairing but sent no key")
		}
		return &answer, nil
	}
	return nil, fmt.Errorf("the server answered the pairing with %q", answer.Status)
}

// ServerLibrary is one of the server's libraries: the root it stores its
// packs under, which every open request names, and the label the WebUI
// shows.
type ServerLibrary struct {
	Root  string `json:"root"`
	Label string `json:"label"`
	// Share is the share the library is on, as computers open it,
	// smb://server/share, which an admin sets on the server; "" when none
	// is set, or from an old server.
	Share string `json:"share"`
}

// Downloads is the server's download folder, where an admin's downloads
// wait for an import: the root the server knows it by, and the share it
// is on, smb://server/share, as the server works it out from its own
// mount, or "". Only an admin's computer is told of it; a server from
// before it tells no one.
type Downloads struct {
	Root  string `json:"root"`
	Share string `json:"share"`
}

// LastFolder is the last component of a server path, whichever slash it
// uses.
func LastFolder(path string) string {
	trimmed := strings.TrimRight(path, `/\`)
	if i := strings.LastIndexAny(trimmed, `/\`); i >= 0 {
		trimmed = trimmed[i+1:]
	}
	if trimmed == "" {
		return path
	}
	return trimmed
}

// WhoAmI is who the key belongs to, and what the server ships.
type WhoAmI struct {
	Computer Computer `json:"computer"`
	User     User     `json:"user"`
	Server   struct {
		Version   string          `json:"version"`
		Libraries []ServerLibrary `json:"libraries"`
		Downloads *Downloads      `json:"downloads"`
		// Prints are the server's print folders that are in no library, each
		// with its share, as a library is; none from a server from before
		// them.
		Prints []ServerLibrary `json:"prints"`
	} `json:"server"`
	Helper *Shipped `json:"helper"`
}

// Shipped is the helper a server offers for this helper's platform, as
// whoami and every wait say it.
type Shipped struct {
	Version string `json:"version"`
	// BuiltAt is when it was built (RFC 3339), which orders two builds of
	// one version as the installer does; empty from an old server.
	BuiltAt string `json:"built_at"`
	// Size and SHA256 are the file's, as the Computers page shows them: what a
	// helper that fetches its own update holds the download to before it
	// unpacks it. 0 and "" from a server from before.
	Size   int64  `json:"size"`
	SHA256 string `json:"sha256"`
}

// Fetchable is whether the server said enough of the helper it offers
// for a download of it to be checked: its size, and a SHA-256.
func (s Shipped) Fetchable() bool {
	sum, err := hex.DecodeString(s.SHA256)
	return s.Version != "" && s.Size > 0 && err == nil && len(sum) == sha256.Size
}

// Time is when the offered helper was built, or zero when the server
// did not say.
func (s Shipped) Time() time.Time {
	t, err := time.Parse(time.RFC3339, s.BuiltAt)
	if err != nil {
		return time.Time{}
	}
	return t
}

// Libraries are the server's libraries. A server from before there could
// be several named its one as `library_root`, which is no longer read.
func (w WhoAmI) Libraries() []ServerLibrary {
	return w.Server.Libraries
}

// ShippedHelper is the helper the server offers, or none (an empty
// Version).
func (w WhoAmI) ShippedHelper() Shipped {
	if w.Helper == nil {
		return Shipped{}
	}
	return *w.Helper
}

// WhoAmI asks who the key belongs to.
func (c *Client) WhoAmI(ctx context.Context) (WhoAmI, error) {
	var w WhoAmI
	_, err := c.do(ctx, c.short, http.MethodGet, apiPrefix+"/whoami", nil, &w, http.StatusOK)
	return w, err
}

// Samples are pack folders the key's account may see, as path segments
// under one of the server's library roots.
type Samples struct {
	LibraryRoot string     `json:"library_root"`
	Label       string     `json:"label"`
	Samples     [][]string `json:"samples"`
}

// LibrarySamples asks for folders to check a library folder against, in
// the library at `root`.
func (c *Client) LibrarySamples(ctx context.Context, root string) (Samples, error) {
	path := apiPrefix + "/library/samples?" + url.Values{"root": {root}}.Encode()
	var s Samples
	_, err := c.do(ctx, c.short, http.MethodGet, path, nil, &s, http.StatusOK)
	if err == nil && s.Label == "" {
		s.Label = LastFolder(s.LibraryRoot)
	}
	return s, err
}

// DownloadsSamples asks for a few of the files and folders waiting in the
// server's download folder, to find that folder here by. The answer's
// label is empty: a server has one download folder. None while it is
// empty.
func (c *Client) DownloadsSamples(ctx context.Context) (Samples, error) {
	var answer struct {
		Root    string     `json:"root"`
		Samples [][]string `json:"samples"`
	}
	_, err := c.do(ctx, c.short, http.MethodGet, apiPrefix+"/downloads/samples", nil, &answer, http.StatusOK)
	return Samples{LibraryRoot: answer.Root, Samples: answer.Samples}, err
}

// PrintsSamples asks for a few of the print files in the server's print
// folder at `root`, to find that folder here by.
func (c *Client) PrintsSamples(ctx context.Context, root string) (Samples, error) {
	path := apiPrefix + "/prints/samples?" + url.Values{"root": {root}}.Encode()
	var answer struct {
		Root    string     `json:"root"`
		Samples [][]string `json:"samples"`
	}
	_, err := c.do(ctx, c.short, http.MethodGet, path, nil, &answer, http.StatusOK)
	return Samples{LibraryRoot: answer.Root, Samples: answer.Samples}, err
}

// HelperInfo describes this program.
type HelperInfo struct {
	Version  string `json:"version"`
	Platform string `json:"platform"`
	// BuiltAt is when this helper was built (RFC 3339), with which the
	// server orders two builds of one version.
	BuiltAt string   `json:"built_at,omitempty"`
	Kinds   []string `json:"kinds"`
}

// SlicerInfo is one slicer as reported to the server.
type SlicerInfo struct {
	ID           string   `json:"id"`
	Name         string   `json:"name"`
	Version      string   `json:"version"`
	Technologies []string `json:"technologies"`
	Formats      []string `json:"formats"`
	// MoreFormats are those that a server before 0.2.3 would refuse the
	// whole report for (PlainFormats). Such a server passes this field over.
	MoreFormats []string `json:"more_formats,omitempty"`
}

// LibraryInfo names a server library root this helper has a folder for.
type LibraryInfo struct {
	Root *string `json:"root"`
}

// State is the body of every wait.
type State struct {
	Helper  HelperInfo   `json:"helper"`
	Slicers []SlicerInfo `json:"slicers"`
	// Libraries is every library this helper has a folder for.
	Libraries []LibraryInfo `json:"libraries"`
	// Downloads is the server's download folder, when this helper has a
	// folder for it.
	Downloads *LibraryInfo `json:"downloads,omitempty"`
	// Prints are the server's print folders this helper has a folder for.
	Prints []LibraryInfo `json:"prints,omitempty"`
	// Activity is the stamp of what was running that the last wait
	// answered: a wait sent with one the server no longer has answers at
	// once, and a held one answers when it changes.
	Activity string `json:"activity,omitempty"`
}

// Model is the model an open or show_file request is about.
type Model struct {
	ID         int     `json:"id"`
	PackID     int     `json:"pack_id"`
	Name       string  `json:"name"`
	Format     string  `json:"format"`
	Technology *string `json:"technology"`
	SizeBytes  int64   `json:"size_bytes"`
}

// Pack is the pack an open_folder or open_models request is about.
type Pack struct {
	ID   int    `json:"id"`
	Name string `json:"name"`
}

// Print is the print whose file a show_print request names.
type Print struct {
	ID   int    `json:"id"`
	Name string `json:"name"`
}

// File is the sliced file an open_sliced request names, or the document of
// an open_document request.
type File struct {
	Name      string `json:"name"`
	Format    string `json:"format"`
	SizeBytes int64  `json:"size_bytes"`
}

// ModelFile is one model of an open_models request, with its own path
// under the library root.
type ModelFile struct {
	Model
	Path []string `json:"path"`
}

// Request is one piece of work handed over by a wait.
type Request struct {
	ID     string `json:"id"`
	Kind   string `json:"kind"`
	Slicer string `json:"slicer"`
	Model  *Model `json:"model"`
	Pack   *Pack  `json:"pack"`
	Print  *Print `json:"print"`
	File   *File  `json:"file"`
	// Models is an open_models request's files, each with its own path.
	Models         []ModelFile `json:"models"`
	LibraryRoot    string      `json:"library_root"`
	Path           []string    `json:"path"`
	RequestedBy    string      `json:"requested_by"`
	RequestedAt    string      `json:"requested_at"`
	BrowserAddress string      `json:"browser_address"`
}

// WaitAnswer is what a wait returns.
type WaitAnswer struct {
	Requests  []Request       `json:"requests"`
	Wait      int             `json:"wait"`
	Libraries []ServerLibrary `json:"libraries"`
	// Downloads is the server's download folder, on an admin's computer.
	Downloads *Downloads `json:"downloads"`
	// Prints are the server's print folders that are in no library.
	Prints []ServerLibrary `json:"prints"`
	// TestedSlicers are the ids of the slicers ticked as tested on My
	// computers, for the whole server. Nil from a server from before the
	// ticks, which says nothing of them.
	TestedSlicers *[]string `json:"tested_slicers"`
	// Activity is a stamp of what is running on the server, which changes
	// when a task starts, ends, pauses or resumes. Nil from a server from
	// before it.
	Activity *string `json:"activity"`
	// Helper is the helper the server offers for this platform, every
	// answer: JSON null when it offers none, and absent from a server from
	// before, which said it only in whoami.
	Helper json.RawMessage `json:"helper"`
}

// OfferedHelper is the helper this answer says the server offers, and
// whether it said: a server that offers none says so with an empty
// Version, and an old one says nothing.
func (w WaitAnswer) OfferedHelper() (Shipped, bool) {
	if len(w.Helper) == 0 {
		return Shipped{}, false
	}
	var offered *Shipped
	if err := json.Unmarshal(w.Helper, &offered); err != nil {
		return Shipped{}, false
	}
	if offered == nil {
		return Shipped{}, true
	}
	return *offered, true
}

// ServerLibraries are the server's libraries as this wait found them.
func (w WaitAnswer) ServerLibraries() []ServerLibrary {
	return w.Libraries
}

// Wait holds a long poll open until the server has work, or nothing.
func (c *Client) Wait(ctx context.Context, state State) (WaitAnswer, error) {
	var answer WaitAnswer
	_, err := c.do(ctx, c.long, http.MethodPost, waitPath, state, &answer, http.StatusOK)
	return answer, err
}

// Result is what became of one request.
type Result struct {
	OK     bool   `json:"ok"`
	Error  string `json:"error,omitempty"`
	Detail string `json:"detail,omitempty"`
}

// Failed builds a failed result.
func Failed(code, detail string) Result {
	return Result{OK: false, Error: code, Detail: detail}
}

// Report sends one result. A request the server no longer knows, or one
// already answered, is not an error worth retrying, so both return nil.
func (c *Client) Report(ctx context.Context, requestID string, result Result) error {
	path := apiPrefix + "/requests/" + url.PathEscape(requestID) + "/result"
	_, err := c.do(ctx, c.short, http.MethodPost, path, result, nil, http.StatusNoContent)
	var apiErr *APIError
	if errors.As(err, &apiErr) && (apiErr.Status == http.StatusNotFound || apiErr.Status == http.StatusConflict) {
		return nil
	}
	return err
}

// Printer is one monitored printer, summed up by the server in a line.
// WebURL is the printer's own front page (Mainsail, say); see
// printers.WebPage before opening it.
type Printer struct {
	ID      int    `json:"id"`
	Name    string `json:"name"`
	Online  bool   `json:"online"`
	Summary string `json:"summary"`
	WebURL  string `json:"web_url"`
	// Printing is a print under way, printing or paused: the icon's blue
	// dot. Glance is its line in the tooltip, written by the server, with
	// "{eta}" where its finish goes; ETA is that finish in UTC (RFC 3339),
	// empty when there is none - a paused print, or one just started.
	// Absent from a server from before them, which prints nothing in the
	// tooltip.
	Printing bool   `json:"printing"`
	Glance   string `json:"glance"`
	ETA      string `json:"eta"`
	// State is the key of the one of Printers.States it is in. Page is its
	// page on the server, a path, for a printer with no web page of its
	// own to open.
	State string `json:"state"`
	Page  string `json:"page"`
}

// PrinterState is one of the states a printer is in, as the menu names
// it: "Needs attention".
type PrinterState struct {
	Key  string `json:"key"`
	Name string `json:"name"`
}

// Printers is what each monitored printer is doing, and how many seconds
// to wait before asking again.
type Printers struct {
	Printers []Printer `json:"printers"`
	// States are the states in the menu's order, and Printers then every
	// printer in use. None from a server from before them, which sends
	// only the printers with live status.
	States []PrinterState `json:"states"`
	Poll   int            `json:"poll"`
}

// Printers asks what each monitored printer is doing. The server reads
// the printers; this never talks to one. ErrNotOffered means the server
// is too old to say.
func (c *Client) Printers(ctx context.Context) (Printers, error) {
	var p Printers
	_, err := c.do(ctx, c.short, http.MethodGet, apiPrefix+"/printers?states=1", nil, &p, http.StatusOK)
	var apiErr *APIError
	if errors.As(err, &apiErr) && apiErr.Status == http.StatusNotFound {
		return Printers{}, ErrNotOffered
	}
	return p, err
}

// Task is one task the server is running. The server writes every word
// of it - Line, Details, Glance - so a wording change needs no new
// helper; Words is what a server from before those were sent says
// instead. Share is nil while its total is not known. Page is the
// server path its line opens, empty on a viewer's key.
type Task struct {
	Kind    string   `json:"kind"`
	Words   string   `json:"words"`
	Share   *float64 `json:"share"`
	Line    string   `json:"line"`
	Details []string `json:"details"`
	Glance  string   `json:"glance"`
	Page    string   `json:"page"`
}

// PausedTask is a task waiting for its Resume.
type PausedTask struct {
	Kind  string `json:"kind"`
	Words string `json:"words"`
}

// FinishedTask is a job slot's last job, over: Outcome is "finished",
// "stopped" or "failed", At when, Lines the start of its result.
type FinishedTask struct {
	Kind    string   `json:"kind"`
	Words   string   `json:"words"`
	Outcome string   `json:"outcome"`
	At      string   `json:"at"`
	Lines   []string `json:"lines"`
	Line    string   `json:"line"`
	Page    string   `json:"page"`
}

// Warning is one of the tool's warnings, as the top bar's orange icon
// lists them: Spoolman not answering, for a start. The server writes its
// Line, with "{since}" where the moment it began goes, which Since holds
// and the helper writes in this computer's own clock, as a print's finish
// is. Page is the server path its line opens, empty on a key whose
// account cannot open it. Notify says whether it is told in a
// notification, once. Key is what put it there, which with Since tells
// one warning from the next.
type Warning struct {
	Key    string `json:"key"`
	Line   string `json:"line"`
	Since  string `json:"since"`
	Page   string `json:"page"`
	Notify bool   `json:"notify"`
}

// Notice is what a computer is told once, in a notification, with no
// mark on the icon: a library that is ready. The server writes its Line,
// and lists it until it is dismissed there. Key tells one from the next;
// Page is the server path a click opens.
type Notice struct {
	Key  string `json:"key"`
	Line string `json:"line"`
	Page string `json:"page"`
}

// Activity is what the server is doing, as its top bar's progress control
// shows it, and how many seconds to wait before asking again. A viewer's
// key gets the tasks in plain words and nothing paused or finished.
// Warnings are the tool's, for every key; none from a server from before
// them.
type Activity struct {
	Tasks    []Task         `json:"tasks"`
	Paused   []PausedTask   `json:"paused"`
	Finished []FinishedTask `json:"finished"`
	Warnings []Warning      `json:"warnings"`
	Notices  []Notice       `json:"notices"`
	Poll     int            `json:"poll"`
}

// Activity asks what the server is doing. ErrNotOffered means the server
// is too old to say.
func (c *Client) Activity(ctx context.Context) (Activity, error) {
	var a Activity
	_, err := c.do(ctx, c.short, http.MethodGet, apiPrefix+"/activity", nil, &a, http.StatusOK)
	var apiErr *APIError
	if errors.As(err, &apiErr) && apiErr.Status == http.StatusNotFound {
		return Activity{}, ErrNotOffered
	}
	return a, err
}

// PageURL is one of the server's own pages, at a path the server sent -
// a task's page - or "" when the path is anything else. Only a path is
// taken, joined to the address the user typed: never a scheme, a host,
// a "//" that a browser reads as another host, a backslash that some
// read as a slash, or a control character.
func (c *Client) PageURL(path string) string {
	if !strings.HasPrefix(path, "/") || strings.HasPrefix(path, "//") || strings.ContainsAny(path, "\\") {
		return ""
	}
	for _, r := range path {
		if r < 0x20 || r == 0x7f {
			return ""
		}
	}
	u, err := url.Parse(path)
	if err != nil || u.Scheme != "" || u.Host != "" || u.User != nil || u.Opaque != "" {
		return ""
	}
	return c.base + path
}

// ErrNotTheOneOffered is a fetched helper whose size or SHA-256 is not
// the one the server offered: never unpacked, and never started. Every
// such error is a *NotOfferedError, which says which.
var ErrNotTheOneOffered = errors.New("the download is not the helper the server offers")

// NotOfferedError says how a fetched helper differs from the one the
// server offered.
type NotOfferedError struct {
	// Why is the difference, as a person reads it: "its SHA-256 is not
	// the one the server stated".
	Why string
}

func (e *NotOfferedError) Error() string { return ErrNotTheOneOffered.Error() + ": " + e.Why }

// Is makes every NotOfferedError an ErrNotTheOneOffered.
func (e *NotOfferedError) Is(target error) bool { return target == ErrNotTheOneOffered }

// FetchHelper downloads the helper this server offers for this helper's
// platform, which it names in the User-Agent, into `into`, and checks it is
// `offered`: exactly its size, and its SHA-256. Nothing past the size is read.
// On an error, what was written to `into` is not the helper and must be thrown
// away.
func (c *Client) FetchHelper(ctx context.Context, offered Shipped, into io.Writer) error {
	if !offered.Fetchable() {
		return errors.New("the server did not say the size and SHA-256 of the helper it offers")
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, c.base+apiPrefix+"/download", nil)
	if err != nil {
		return err
	}
	req.Header.Set("User-Agent", buildinfo.UserAgent())
	if c.key != "" {
		req.Header.Set("Authorization", "Bearer "+c.key)
	}
	resp, err := newHTTP(fetchTimeout).Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 300 && resp.StatusCode < 400 {
		return ErrRedirect
	}
	if resp.StatusCode != http.StatusOK {
		data, _ := io.ReadAll(io.LimitReader(resp.Body, maxBody))
		return apiError(resp, data)
	}
	sum := sha256.New()
	got, err := io.Copy(io.MultiWriter(into, sum), io.LimitReader(resp.Body, offered.Size+1))
	if err != nil {
		return err
	}
	if got != offered.Size {
		if got > offered.Size {
			return &NotOfferedError{Why: fmt.Sprintf("it is larger than the %d bytes the server stated", offered.Size)}
		}
		return &NotOfferedError{Why: fmt.Sprintf("it is %d bytes, where the server stated %d", got, offered.Size)}
	}
	if hex.EncodeToString(sum.Sum(nil)) != strings.ToLower(offered.SHA256) {
		return &NotOfferedError{Why: "its SHA-256 is not the one the server stated"}
	}
	return nil
}

// Revoke removes this computer from the server, which makes its key
// stop working. Used when the helper is uninstalled.
func (c *Client) Revoke(ctx context.Context) error {
	_, err := c.do(ctx, c.short, http.MethodDelete, apiPrefix+"/computer", nil, nil, http.StatusNoContent)
	return err
}

// maxPlainFormats is how many formats of one slicer a server before 0.2.3
// accepts.
const maxPlainFormats = 32

// PlainFormats splits a slicer's formats into the two fields of a report:
// the first 32 of one word, which every server accepts, and the others. The
// first list is never empty, because no server accepts that: a slicer
// of "gcode.3mf" alone is reported as "gcode3mf" too, which no file is.
func PlainFormats(formats []string) (plain, more []string) {
	for _, format := range formats {
		if strings.Contains(format, ".") || len(plain) == maxPlainFormats {
			more = append(more, format)
			continue
		}
		plain = append(plain, format)
	}
	if len(plain) == 0 && len(more) > 0 {
		plain = []string{strings.ReplaceAll(more[0], ".", "")}
	}
	return plain, more
}
