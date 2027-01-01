package macdesk

import (
	"context"
	"go/ast"
	"go/parser"
	"go/token"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"omnichest3d/helper/internal/opener"
	"omnichest3d/helper/internal/protocol"
	netshare "omnichest3d/helper/internal/share"
	"omnichest3d/helper/internal/slicers"
)

// The mount table as the test Mac's showed it, with the shares Finder
// opened.
var macMounts = []mount{
	{Point: "/", FSType: "apfs", Source: "/dev/disk3s1s1"},
	{Point: "/dev", FSType: "devfs", Source: "devfs"},
	{Point: "/System/Volumes/Data", FSType: "apfs", Source: "/dev/disk3s5"},
	{Point: "/System/Volumes/Data/home", FSType: "autofs", Source: "map auto_home"},
	{Point: "/Volumes/stl_lib", FSType: "smbfs", Source: "//editor@tower.home/stl_lib"},
	{Point: "/Volumes/Software", FSType: "smbfs", Source: "//editor@tower.home/Software"},
}

// TestTheMountTableNamesTheShares: an SMB mount's source names the user,
// the server and the share, %XX and a domain aside; nothing else is a
// share Finder can open again.
func TestTheMountTableNamesTheShares(t *testing.T) {
	for _, c := range []struct {
		source, user string
		want         netshare.Address
	}{
		{"//editor@tower.home/Software", "editor", netshare.Address{Server: "tower.home", Name: "Software"}},
		{"//editor@tower/stl_lib", "editor", netshare.Address{Server: "tower", Name: "stl_lib"}},
		{"//tower.home/Software", "", netshare.Address{Server: "tower.home", Name: "Software"}},
		{"//GUEST:@tower/Public", "GUEST", netshare.Address{Server: "tower", Name: "Public"}},
		{"//HOME;editor@tower/3D%20Models", "editor", netshare.Address{Server: "tower", Name: "3D Models"}},
		{"//j%40ne@tower/Software", "j@ne", netshare.Address{Server: "tower", Name: "Software"}},
	} {
		user, got, ok := smbShare(mount{Point: "/Volumes/x", FSType: "smbfs", Source: c.source})
		if !ok || user != c.user || got != c.want {
			t.Errorf("%s: %q %+v %v", c.source, user, got, ok)
		}
	}
	for _, m := range []mount{
		{Point: "/", FSType: "apfs", Source: "/dev/disk3s1s1"},
		{Point: "/Volumes/nfs", FSType: "nfs", Source: "tower.home:/mnt/user/Software"},
		{Point: "/Volumes/x", FSType: "smbfs", Source: "tower/Software"},
		{Point: "/Volumes/x", FSType: "smbfs", Source: "//tower"},
	} {
		if _, a, ok := smbShare(m); ok {
			t.Errorf("%+v was taken as the share %+v", m, a)
		}
	}
	if got := shareFolders(append(slices.Clone(macMounts), mount{Point: "/Volumes/nfs", FSType: "nfs", Source: "tower:/x"})); !slices.Equal(got,
		[]string{"/Volumes/stl_lib", "/Volumes/Software", "/Volumes/nfs"}) {
		t.Errorf("shares: %q", got)
	}
}

// TestAnotherAccountsShareIsNotOurs: with a share open in another
// account as well, as the test Mac had it, this account sees only its
// own shares. One the other account alone has open is closed for this
// one: the book does not take it in, the search does not try it, and it
// is opened again at login. The Mac's own disks are root's, an NFS
// share is read as whoever reads it, and a disk plugged in is anyone's;
// all of them stay.
func TestAnotherAccountsShareIsNotOurs(t *testing.T) {
	const me, them = 502, 504
	table := []mount{
		{Point: "/", FSType: "apfs", Source: "/dev/disk3s1s1", Owner: 0},
		{Point: "/Volumes/Software", FSType: "smbfs", Source: "//editor@tower.home/Software", Owner: them},
		{Point: "/Volumes/stl_lib", FSType: "smbfs", Source: "//editor@tower.home/stl_lib", Owner: me},
		{Point: "/Volumes/nfs", FSType: "nfs", Source: "tower:/mnt/user/Software", Owner: them},
		{Point: "/Volumes/USB", FSType: "exfat", Source: "/dev/disk5s1", Owner: them},
	}
	mine := ours(table, me)
	var points []string
	for _, m := range mine {
		points = append(points, m.Point)
	}
	if !slices.Equal(points, []string{"/", "/Volumes/stl_lib", "/Volumes/nfs", "/Volumes/USB"}) {
		t.Errorf("ours: %q", points)
	}
	if got := ours(table, them); len(got) != 4 || got[1].Point != "/Volumes/Software" {
		t.Errorf("theirs: %+v", got)
	}

	book := shareBook{}
	book.note(mine)
	if _, ok := book["/Volumes/Software"]; ok || book["/Volumes/stl_lib"] != "//editor@tower.home/stl_lib" {
		t.Errorf("book: %v", book)
	}
	if got := mountOf(mine, netshare.Address{Server: "tower.home", Name: "Software"}); got != "" {
		t.Errorf("their share was taken as open here, at %s", got)
	}
	if got := shareFolders(mine); slices.Contains(got, "/Volumes/Software") {
		t.Errorf("their share is searched: %q", got)
	}
	// This account's library was on the share before; at login it is
	// opened again, though another account has it open.
	book["/Volumes/Software"] = "//editor@tower.home/Software"
	if got := sharesToReopen(mine, book, []string{"/Volumes/Software/3DPrinting/Models"}); !slices.Equal(got,
		[]string{"smb://tower.home/Software"}) {
		t.Errorf("reopened: %q", got)
	}
}

// TestAShareAnotherAccountHoldsGivesSlicersNothing: the four cases
// measured on the test Mac. A model on this account's copy at
// /Volumes/Software-1 is refused while another account has the share's own
// folder, whichever opened first; it goes to the slicer when that copy is
// alone, from the share's own folder, and from any other share or disk.
func TestAShareAnotherAccountHoldsGivesSlicersNothing(t *testing.T) {
	const me, them = 502, 504
	model := "/Volumes/Software-1/3DPrinting/Models/Articulated Models/articulated centipedes/Head.stl"
	mine := mount{Point: "/Volumes/Software-1", FSType: "smbfs", Source: "//editor@tower.home/Software", Owner: me}
	theirs := mount{Point: "/Volumes/Software", FSType: "smbfs", Source: "//editor@tower.home/Software", Owner: them}
	disk := mount{Point: "/", FSType: "apfs", Source: "/dev/disk3s1s1"}
	stlLib := mount{Point: "/Volumes/stl_lib", FSType: "smbfs", Source: "//editor@tower.home/stl_lib", Owner: me}
	want := "Another account has a handle on smb://tower.home/Software share. " +
		"Close the share in that account, or restart, then open the model again."
	for _, c := range []struct {
		name   string
		mounts []mount
		files  []string
		want   string
	}{
		{"theirs opened first", []mount{disk, theirs, mine}, []string{model}, want},
		{"mine opened first", []mount{disk, mine, theirs}, []string{model}, want},
		{"one of several models", []mount{disk, theirs, mine, stlLib}, []string{"/Volumes/stl_lib/Vase.stl", model}, want},
		{"mine alone", []mount{disk, mine}, []string{model}, ""},
		{"mine at the share's own folder", []mount{disk,
			{Point: "/Volumes/Software", FSType: "smbfs", Source: "//editor@tower.home/Software", Owner: me},
			{Point: "/Volumes/Software-1", FSType: "smbfs", Source: "//editor@tower.home/Software", Owner: them}},
			[]string{"/Volumes/Software/3DPrinting/Models/Head.stl"}, ""},
		{"another share", []mount{disk, theirs, mine, stlLib}, []string{"/Volumes/stl_lib/Vase.stl"}, ""},
		{"this Mac's own disk", []mount{disk, theirs, mine}, []string{"/Users/someone/Head.stl"}, ""},
		{"another share of theirs", []mount{disk, mine,
			{Point: "/Volumes/stl_lib", FSType: "smbfs", Source: "//editor@tower.home/stl_lib", Owner: them}},
			[]string{model}, ""},
	} {
		if got := heldElsewhere(c.files, c.mounts, me); got != c.want {
			t.Errorf("%s: %q", c.name, got)
		}
	}
}

func TestTheServersPathIsTriedFromItsTail(t *testing.T) {
	got := candidates("/mnt/nas/shared/3DPrinting/Models", []string{"/Volumes/Software"})
	want := []string{
		"/Volumes/Software/mnt/nas/shared/3DPrinting/Models",
		"/Volumes/Software/nas/shared/3DPrinting/Models",
		"/Volumes/Software/shared/3DPrinting/Models",
		"/Volumes/Software/3DPrinting/Models",
		"/Volumes/Software/Models",
		"/Volumes/Software",
	}
	if !slices.Equal(got, want) {
		t.Errorf("got  %q\nwant %q", got, want)
	}
}

// share makes a folder standing for a share, holding `folders`.
func share(t *testing.T, folders ...string) string {
	t.Helper()
	root := t.TempDir()
	for _, folder := range folders {
		if err := os.MkdirAll(filepath.Join(root, folder), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	return root
}

// TestTheDownloadFolderIsFoundByItsFiles: most of what waits in it is
// files, which tell a folder as folders do.
func TestTheDownloadFolderIsFoundByItsFiles(t *testing.T) {
	downloads := share(t, "A folder")
	for _, name := range []string{"one.zip", "two.rar"} {
		if err := os.WriteFile(filepath.Join(downloads, name), nil, 0o644); err != nil {
			t.Fatal(err)
		}
	}
	mounts := []mount{{Point: share(t, "Models"), FSType: "smbfs"}, {Point: downloads, FSType: "smbfs"}}
	found := search(context.Background(), mounts, "/mnt/nas/stl_dl", [][]string{{"one.zip"}, {"two.rar"}, {"A folder"}})
	if found == nil || found.Path != downloads || found.Found != 3 || found.Of != 3 {
		t.Errorf("%+v", found)
	}
}

var testSamples = [][]string{{"Anime", "Dragon Ball"}, {"Cosplay"}, {"Tools & Toys"}}

const serverRoot = "/mnt/nas/shared/3DPrinting/Models"

// TestTheLibraryIsFoundOnTheShareThatHoldsIt: of two shares, the one
// whose 3DPrinting/Models holds the samples; of two holding it, the
// first in the table; and a folder of this Mac's own disks is never
// tried, though it holds the samples too.
func TestTheLibraryIsFoundOnTheShareThatHoldsIt(t *testing.T) {
	library := []string{"3DPrinting/Models/Anime/Dragon Ball", "3DPrinting/Models/Cosplay", "3DPrinting/Models/Tools & Toys"}
	other := share(t, "Backups", "Models/Anime")
	software := share(t, library...)
	mounts := []mount{{Point: other, FSType: "smbfs"}, {Point: software, FSType: "smbfs"}}
	found := search(context.Background(), mounts, serverRoot, testSamples)
	if found == nil || found.Path != filepath.Join(software, "3DPrinting/Models") || found.Found != 3 || found.Of != 3 {
		t.Fatalf("%+v", found)
	}
	first := share(t, library...)
	found = search(context.Background(), []mount{{Point: first, FSType: "nfs"}, {Point: software, FSType: "smbfs"}}, serverRoot, testSamples)
	if found == nil || found.Path != filepath.Join(first, "3DPrinting/Models") {
		t.Errorf("not the first share holding it: %+v", found)
	}
	local := share(t, library...)
	if found := search(context.Background(), []mount{{Point: local, FSType: "apfs"}, {Point: other, FSType: "smbfs"}}, serverRoot, testSamples); found != nil {
		t.Errorf("a share without the library, or a disk of this Mac's, was offered: %+v", found)
	}
	if found := search(context.Background(), nil, serverRoot, testSamples); found != nil {
		t.Errorf("nothing mounted, yet %+v", found)
	}
}

// TestAFolderSaysItsShareOpenOrClosed: a library's folder names its share
// from the mount it is in while the share is open, and from the book
// once it has closed; a folder on this Mac's own disk, on an NFS share,
// or under a disk mounted where the share was, names none.
func TestAFolderSaysItsShareOpenOrClosed(t *testing.T) {
	book := shareBook{}
	if !book.note(macMounts) || book.note(macMounts) {
		t.Error("noting the same shares twice changed the book twice")
	}
	if len(book) != 2 || book["/Volumes/Software"] != "//editor@tower.home/Software" {
		t.Errorf("book: %v", book)
	}
	models := "/Volumes/Software/3DPrinting/Models"
	if address, root := shareOf(macMounts, book, models); address != "smb://tower.home/Software" || root != "/Volumes/Software" {
		t.Errorf("open: %q %q", address, root)
	}
	closed := slices.DeleteFunc(slices.Clone(macMounts), func(m mount) bool { return m.Point == "/Volumes/Software" })
	if address, root := shareOf(closed, book, models); address != "smb://tower.home/Software" || root != "/Volumes/Software" {
		t.Errorf("closed: %q %q", address, root)
	}
	if address, _ := shareOf(closed, shareBook{}, models); address != "" {
		t.Errorf("a share never seen open: %q", address)
	}
	disk := append(slices.Clone(closed), mount{Point: "/Volumes/Software", FSType: "msdos", Source: "/dev/disk5s1"})
	if address, _ := shareOf(disk, book, models); address != "" {
		t.Errorf("a disk mounted where the share was: %q", address)
	}
	nfs := append(slices.Clone(closed), mount{Point: "/Volumes/Software", FSType: "nfs", Source: "tower:/mnt/user/Software"})
	if address, _ := shareOf(nfs, book, models); address != "" {
		t.Errorf("an NFS share: %q", address)
	}
	for _, folder := range []string{"/Users/maker/Models", "/Volumes/SoftwareX/Models", "", "/Volumes"} {
		if address, _ := shareOf(macMounts, book, folder); address != "" {
			t.Errorf("%q is on %q", folder, address)
		}
	}
	// The share opened again at another folder keeps the old line, so a
	// library saved under it still says its share.
	moved := append(slices.Clone(closed), mount{Point: "/Volumes/Software-1", FSType: "smbfs", Source: "//editor@tower.home/Software"})
	if !book.note(moved) || book["/Volumes/Software"] == "" {
		t.Errorf("book: %v", book)
	}
	if point := mountOf(moved, netshare.Address{Server: "TOWER.home", Name: "software"}); point != "/Volumes/Software-1" {
		t.Errorf("the share is open at %q", point)
	}
	if point := mountOf(moved, netshare.Address{Server: "tower", Name: "Software"}); point != "" {
		t.Errorf("another server's name found %q", point)
	}
}

// TestTheBookIsKeptInItsFile: what was noted is read back, and a file
// that cannot be read is an empty book.
func TestTheBookIsKeptInItsFile(t *testing.T) {
	path := filepath.Join(t.TempDir(), "settings", bookName)
	book := shareBook{}
	book.note(macMounts)
	if err := saveBook(path, book); err != nil {
		t.Fatal(err)
	}
	if info, err := os.Stat(path); err != nil || info.Mode().Perm() != 0o600 {
		t.Errorf("%v %v", info, err)
	}
	if got := loadBook(path); len(got) != 2 || got["/Volumes/stl_lib"] != "//editor@tower.home/stl_lib" {
		t.Errorf("read back: %v", got)
	}
	for _, text := range []string{"", "not json", `{"relative/x": "//a/b", "/Volumes/x": ""}`} {
		if err := os.WriteFile(path, []byte(text), 0o600); err != nil {
			t.Fatal(err)
		}
		if got := loadBook(path); len(got) != 0 {
			t.Errorf("%q read as %v", text, got)
		}
	}
	if got := loadBook(filepath.Join(t.TempDir(), "none")); got == nil || len(got) != 0 {
		t.Errorf("no file: %v", got)
	}
}

// TestAShareOpensAsItWasLastSeenOpen: Finder's sign-in is asked with the
// account and the server name the share was last open under, where the
// book knows them - also when the server names it by another name of
// the same server - and a name a URL cannot hold is escaped.
func TestAShareOpensAsItWasLastSeenOpen(t *testing.T) {
	book := shareBook{"/Volumes/Software": "//editor@tower.home/Software", "/Volumes/Public": "//tower.home/Public"}
	sameServer := func(x, y string) bool {
		short := func(s string) string { name, _, _ := strings.Cut(strings.ToLower(s), "."); return name }
		return short(x) == short(y) && x != "nas"
	}
	for _, c := range []struct {
		a    netshare.Address
		want string
	}{
		{netshare.Address{Server: "tower.home", Name: "Software"}, "smb://editor@tower.home/Software"},
		{netshare.Address{Server: "TOWER.HOME", Name: "software"}, "smb://editor@TOWER.HOME/software"},
		// The server's own address for it, as the admin typed it.
		{netshare.Address{Server: "tower", Name: "Software"}, "smb://editor@tower.home/Software"},
		{netshare.Address{Server: "nas", Name: "Software"}, "smb://nas/Software"},
		{netshare.Address{Server: "tower", Name: "Other"}, "smb://tower/Other"},
		{netshare.Address{Server: "tower.home", Name: "Public"}, "smb://tower.home/Public"},
		{netshare.Address{Server: "tower", Name: "3D Models?#"}, "smb://tower/3D%20Models%3F%23"},
	} {
		as, user := opening(book, c.a, sameServer)
		if got := shareURL(as, user); got != c.want {
			t.Errorf("%+v: %s, want %s", c.a, got, c.want)
		}
	}
	asked := 0
	opening(shareBook{"/Volumes/Software": "//editor@tower.home/Software"}, netshare.Address{Server: "tower.home", Name: "Software"},
		func(x, y string) bool { asked++; return false })
	if asked != 0 {
		t.Error("the server's names were looked up for a share the book names as it is")
	}
}

// TestNamesAreSpelledBeforeTheyAreJoined: every part of a joined path is
// spelled as a Mac lists it (spelling_darwin_test.go has the Mac's own
// spellings); ASCII and bytes that are not UTF-8 are left as they are.
func TestNamesAreSpelledBeforeTheyAreJoined(t *testing.T) {
	root := "/Volumes/Software/3DPrinting/Models"
	if got, want := (paths{}).Join(root, "Marvel", "Barton", "Braço_Direito.stl"),
		filepath.Join(root, "Marvel", "Barton", decompose("Braço_Direito.stl")); got != want {
		t.Errorf("%+q, want %+q", got, want)
	}
	for _, s := range []string{"LUNA 2-2 FIX.stl", "", "a\xffb", "\xc3"} {
		if got := decompose(s); got != s {
			t.Errorf("decompose(%+q) = %+q", s, got)
		}
	}
	if !(paths{}).Under(decompose(root+"/Partie latérale"), root) {
		t.Error("a joined path is not under its folder")
	}
}

type shown struct {
	folders, files []string
}

func (s *shown) Launch(program string, args []string, dir string) error  { return nil }
func (s *shown) Activate(appID string, args []string) error              { return nil }
func (s *shown) StartSandboxed(slicers.Slicer, []string, []string) error { return nil }
func (s *shown) OpenFolder(path string) error                            { s.folders = append(s.folders, path); return nil }
func (s *shown) ShowFile(path string) error                              { s.files = append(s.files, path); return nil }
func (s *shown) OpenDocument(path string) error                          { return nil }

// TestARequestResolvesUnderTheMacFolder: the opener, given the Mac's
// rules and files, finds a pack's folder and a model's file under the
// library's folder, and says a share the Mac can open again is closed
// when the library's folder has gone with it - the request that the
// helper follows with *Open the share*.
func TestARequestResolvesUnderTheMacFolder(t *testing.T) {
	root := share(t, "Anime/Dragon Ball")
	model := filepath.Join(root, "Anime", "Dragon Ball", "LUNA 2-2 FIX.stl")
	if err := os.WriteFile(model, []byte("solid"), 0o644); err != nil {
		t.Fatal(err)
	}
	gone := filepath.Join(t.TempDir(), "Volumes", "Software", "3DPrinting", "Models")
	libraries := []opener.Library{{ServerRoot: serverRoot, Local: root}, {ServerRoot: "/mnt/nas/stl_lib", Local: gone, Share: "smb://tower.home/stl_lib"}}
	seen := &shown{}
	o := &opener.Opener{
		Libraries: func() []opener.Library { return libraries },
		Files:     files{},
		Launcher:  seen,
		Paths:     paths{},
	}
	pack := &protocol.Pack{ID: 1, Name: "Dragon Ball"}
	if r := o.Handle(protocol.Request{ID: "r-1", Kind: protocol.KindOpenFolder, Pack: pack, LibraryRoot: serverRoot,
		Path: []string{"Anime", "Dragon Ball"}}); !r.OK {
		t.Errorf("open folder: %+v", r)
	}
	if r := o.Handle(protocol.Request{ID: "r-2", Kind: protocol.KindShowFile, Model: &protocol.Model{Format: "stl"},
		LibraryRoot: serverRoot, Path: []string{"Anime", "Dragon Ball", "LUNA 2-2 FIX.stl"}}); !r.OK {
		t.Errorf("show file: %+v", r)
	}
	if !slices.Equal(seen.folders, []string{filepath.Join(root, "Anime", "Dragon Ball")}) || !slices.Equal(seen.files, []string{model}) {
		t.Errorf("folders %q, files %q", seen.folders, seen.files)
	}
	if r := o.Handle(protocol.Request{ID: "r-3", Kind: protocol.KindOpenFolder, Pack: pack, LibraryRoot: serverRoot,
		Path: []string{"Anime", ".."}}); r.OK {
		t.Error("a path climbing out of the library was opened")
	}
	closed := o.Handle(protocol.Request{Kind: protocol.KindOpenFolder, Pack: pack, LibraryRoot: "/mnt/nas/stl_lib", Path: []string{"Anime"}})
	if closed.OK || closed.Error != protocol.ErrShareClosed ||
		closed.Detail != gone+" - its share, smb://tower.home/stl_lib, is not open on this computer" {
		t.Errorf("a share the Mac can open again: %+v", closed)
	}
}

// TestTheShareIsNeverRead: finding the library and opening a model only ask
// whether a path is there and what it is. Opening a file or listing a folder on
// a share brings macOS's network-volume question up, for every build of the
// helper again, so no file of this package may do either, but those that touch
// only the helper's own files: its app, its settings folder, its lock, the
// update it fetched into that folder (unpack.go); and applications.go, which
// reads apps in the Applications folders alone
// (TestOnlyTheApplicationsFoldersAreRead).
func TestTheShareIsNeverRead(t *testing.T) {
	ownFilesOnly := map[string]bool{
		"book.go": true, "bundle.go": true, "single.go": true, "login_darwin.go": true,
		"install_darwin.go": true, "tray_darwin.go": true, "applications.go": true, "unpack.go": true,
	}
	reads := map[string]bool{
		"os.Open": true, "os.OpenFile": true, "os.ReadFile": true, "os.ReadDir": true, "os.Create": true,
		"os.CreateTemp": true, "os.DirFS": true, "os.CopyFS": true,
		"filepath.Walk": true, "filepath.WalkDir": true, "filepath.Glob": true,
		"fs.ReadDir": true, "fs.ReadFile": true, "fs.WalkDir": true, "fs.Glob": true, "fs.Sub": true,
		"ioutil.ReadDir": true, "ioutil.ReadFile": true, "syscall.Open": true, "unix.Open": true, "unix.Getdirentries": true,
	}
	names, err := filepath.Glob("*.go")
	if err != nil || len(names) == 0 {
		t.Fatal(names, err)
	}
	checked := 0
	for _, name := range names {
		if strings.HasSuffix(name, "_test.go") || ownFilesOnly[name] {
			continue
		}
		file, err := parser.ParseFile(token.NewFileSet(), name, nil, 0)
		if err != nil {
			t.Fatal(err)
		}
		checked++
		ast.Inspect(file, func(n ast.Node) bool {
			call, ok := n.(*ast.CallExpr)
			if !ok {
				return true
			}
			if sel, ok := call.Fun.(*ast.SelectorExpr); ok {
				if pkg, ok := sel.X.(*ast.Ident); ok && reads[pkg.Name+"."+sel.Sel.Name] {
					t.Errorf("%s calls %s.%s", name, pkg.Name, sel.Sel.Name)
				}
			}
			return true
		})
	}
	if checked < 8 {
		t.Errorf("only %d files checked", checked)
	}
}
