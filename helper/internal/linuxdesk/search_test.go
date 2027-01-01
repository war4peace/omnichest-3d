//go:build linux

package linuxdesk

import (
	"context"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"omnichest3d/helper/internal/opener"
	"omnichest3d/helper/internal/protocol"
	"omnichest3d/helper/internal/slicers"
)

// The test desktop's own lines: the fstab CIFS mount, the document portal, and
// gvfs.
const testMountinfo = `411 46 0:65 / /mnt/tower-software ro,relatime shared:763 - cifs //tower/Software rw,vers=3.0,username=editor
474 267 0:71 / /run/user/1000/doc rw,nosuid,nodev,relatime shared:819 - fuse.portal portal rw,user_id=1000
3620 267 0:89 / /run/user/1000/gvfs rw,nosuid,nodev,relatime shared:915 - fuse.gvfsd-fuse gvfsd-fuse rw,user_id=1000
22 1 8:2 / / rw,relatime shared:1 - ext4 /dev/sda2 rw
90 46 0:70 / /mnt/my\040models rw,relatime shared:3 master:2 - nfs4 tower:/mnt/user/Models rw
`

func TestTheMountTableIsRead(t *testing.T) {
	mounts := parseMountinfo(testMountinfo)
	if len(mounts) != 5 {
		t.Fatalf("%d mounts: %+v", len(mounts), mounts)
	}
	if m := mounts[0]; m.Point != "/mnt/tower-software" || m.FSType != "cifs" || m.Source != "//tower/Software" {
		t.Errorf("%+v", m)
	}
	// An optional field more, and a space written as \040.
	if m := mounts[4]; m.Point != "/mnt/my models" || m.FSType != "nfs4" {
		t.Errorf("%+v", m)
	}
}

// TestTheSharesAreTriedKernelMountsFirst: the fstab mount before the
// shares Files has open, and those before Dolphin's; nothing else is a
// share, and of gvfs's folders only SMB and NFS shares are.
func TestTheSharesAreTriedKernelMountsFirst(t *testing.T) {
	table := testMountinfo + "500 267 0:95 / /run/user/1000/kio-fuse-AbCdEf rw - fuse.kio-fuse kio-fuse rw\n"
	listed := map[string][]string{
		"/run/user/1000/gvfs":                               {"sftp:host=box", "smb-share:server=tower,share=software", "nfs:host=tower,prefix=%2Fmnt"},
		"/run/user/1000/kio-fuse-AbCdEf/smb":                {"editor@tower"},
		"/run/user/1000/kio-fuse-AbCdEf/smb/editor@tower":   {"software"},
		"/run/user/1000/kio-fuse-AbCdEf/smb/never-asked-of": {"x"},
	}
	asked := []string{}
	got := shareFolders(parseMountinfo(table), func(dir string) []string {
		asked = append(asked, dir)
		return listed[dir]
	})
	want := []string{
		"/mnt/tower-software",
		"/mnt/my models",
		"/run/user/1000/gvfs/smb-share:server=tower,share=software",
		"/run/user/1000/gvfs/nfs:host=tower,prefix=%2Fmnt",
		"/run/user/1000/kio-fuse-AbCdEf/smb/editor@tower/software",
	}
	if !slices.Equal(got, want) {
		t.Errorf("got  %q\nwant %q", got, want)
	}
	for _, dir := range asked {
		if dir == "/run/user/1000/doc" || dir == "/" {
			t.Errorf("listed %s, which is no share", dir)
		}
	}
}

func TestTheServersPathIsTriedFromItsTail(t *testing.T) {
	got := candidates("/mnt/nas/shared/3DPrinting/Models", []string{"/mnt/tower-software"})
	want := []string{
		"/mnt/tower-software/mnt/nas/shared/3DPrinting/Models",
		"/mnt/tower-software/nas/shared/3DPrinting/Models",
		"/mnt/tower-software/shared/3DPrinting/Models",
		"/mnt/tower-software/3DPrinting/Models",
		"/mnt/tower-software/Models",
		"/mnt/tower-software",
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
	mounts := []mount{{Point: share(t, "Models"), FSType: "cifs"}, {Point: downloads, FSType: "cifs"}}
	found := search(context.Background(), mounts, "/mnt/nas/stl_dl", [][]string{{"one.zip"}, {"two.rar"}, {"A folder"}})
	if found == nil || found.Path != downloads || found.Found != 3 || found.Of != 3 {
		t.Errorf("%+v", found)
	}
}

var testSamples = [][]string{{"Anime", "Dragon Ball"}, {"Cosplay"}, {"Tools & Toys"}}

const serverRoot = "/mnt/nas/shared/3DPrinting/Models"

// TestTheLibraryIsFoundOnTheShareThatHoldsIt: of two shares, the one
// whose 3DPrinting/Models holds the samples; and with both a kernel
// mount and a Files share holding it, the kernel mount, since it
// outlives a logout.
func TestTheLibraryIsFoundOnTheShareThatHoldsIt(t *testing.T) {
	library := []string{"3DPrinting/Models/Anime/Dragon Ball", "3DPrinting/Models/Cosplay", "3DPrinting/Models/Tools & Toys"}
	other := share(t, "Backups", "Models/Anime")
	files := share(t, library...)
	mounts := []mount{{Point: other, FSType: "cifs"}}

	found := search(context.Background(), []mount{{Point: other, FSType: "cifs"}, {Point: files, FSType: "nfs4"}}, serverRoot, testSamples)
	if found == nil || found.Path != filepath.Join(files, "3DPrinting/Models") || found.Found != 3 || found.Of != 3 {
		t.Fatalf("%+v", found)
	}
	both := share(t, library...)
	found = search(context.Background(), []mount{{Point: both, FSType: "cifs"}, {Point: files, FSType: "cifs"}}, serverRoot, testSamples)
	if found == nil || found.Path != filepath.Join(both, "3DPrinting/Models") {
		t.Errorf("not the first share holding it: %+v", found)
	}
	if found := search(context.Background(), mounts, serverRoot, testSamples); found != nil {
		t.Errorf("a share without the library was offered: %+v", found)
	}
	if found := search(context.Background(), nil, serverRoot, testSamples); found != nil {
		t.Errorf("nothing mounted, yet %+v", found)
	}
}

// TestAShareOpenInFilesIsSearched: gvfs's mount is listed for its shares,
// and the library found in one.
func TestAShareOpenInFilesIsSearched(t *testing.T) {
	gvfs := share(t, "smb-share:server=tower,share=software/3DPrinting/Models/Anime/Dragon Ball",
		"smb-share:server=tower,share=software/3DPrinting/Models/Cosplay")
	found := search(context.Background(), []mount{{Point: gvfs, FSType: "fuse.gvfsd-fuse"}}, serverRoot, testSamples)
	want := filepath.Join(gvfs, "smb-share:server=tower,share=software", "3DPrinting/Models")
	if found == nil || found.Path != want || found.Found != 2 {
		t.Errorf("%+v, want %s", found, want)
	}
}

// TestLinuxPathRules: a Linux name may hold what a Windows one may not,
// but never a slash or a control character; under means past a slash,
// spelled the same.
func TestLinuxPathRules(t *testing.T) {
	for _, ok := range []string{"a:b", "Tools & Toys", `back\slash`, "what?", "R10", ".hidden", "trailing. "} {
		if problem := (paths{}).CheckSegment(ok); problem != nil {
			t.Errorf("%q refused: %s", ok, problem.Reason)
		}
	}
	for _, bad := range []string{"", ".", "..", "a/b", "a\x00b", "a\nb"} {
		if (paths{}).CheckSegment(bad) == nil {
			t.Errorf("%q accepted", bad)
		}
	}
	p := paths{}
	if got := p.Join("/mnt/tower-software/3DPrinting/Models/", "Anime", "x.stl"); got != "/mnt/tower-software/3DPrinting/Models/Anime/x.stl" {
		t.Error(got)
	}
	if !p.Under("/mnt/lib/a/b.stl", "/mnt/lib") || !p.Under("/mnt/lib/a", "/mnt/lib/") {
		t.Error("a file in the folder is not under it")
	}
	for _, path := range []string{"/mnt/lib", "/mnt/lib2/a", "/mnt/LIB/a", "/mnt/other"} {
		if p.Under(path, "/mnt/lib") {
			t.Errorf("%s is under /mnt/lib", path)
		}
	}
	if p.Dir("/usr/bin/prusa-slicer") != "/usr/bin" {
		t.Error(p.Dir("/usr/bin/prusa-slicer"))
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

// TestARequestResolvesUnderTheLinuxFolder: the opener, given Linux's rules
// and files, finds a pack's folder and a model's file under the library's
// folder on this computer, and refuses a path that climbs out of it - the
// requests behind Open folder and Its folder.
func TestARequestResolvesUnderTheLinuxFolder(t *testing.T) {
	root := share(t, "Anime/Dragon Ball")
	model := filepath.Join(root, "Anime", "Dragon Ball", "LUNA 2-2 FIX.stl")
	if err := os.WriteFile(model, []byte("solid"), 0o644); err != nil {
		t.Fatal(err)
	}
	seen := &shown{}
	o := &opener.Opener{
		Libraries: func() []opener.Library { return []opener.Library{{ServerRoot: serverRoot, Local: root}} },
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
}

// TestAShareThatIsNotOpenIsSaidToBe: a folder missing from a library that
// is there is missing; a library folder that is not there at all is a
// share that is not open, and the answer says so.
func TestAShareThatIsNotOpenIsSaidToBe(t *testing.T) {
	root := share(t, "Anime")
	gone := filepath.Join(t.TempDir(), "smb-share:server=tower,share=software", "3DPrinting", "Models")
	libraries := []opener.Library{{ServerRoot: serverRoot, Local: root}, {ServerRoot: "/mnt/nas/stl_lib", Local: gone}}
	o := &opener.Opener{
		Libraries: func() []opener.Library { return libraries },
		Files:     files{},
		Launcher:  &shown{},
		Paths:     paths{},
	}
	pack := &protocol.Pack{ID: 1, Name: "Dragon Ball"}
	missing := o.Handle(protocol.Request{Kind: protocol.KindOpenFolder, Pack: pack, LibraryRoot: serverRoot, Path: []string{"Anime", "Dragon Ball"}})
	if missing.OK || missing.Error != protocol.ErrNotFound || strings.Contains(missing.Detail, "share open") {
		t.Errorf("a folder missing from a library that is there: %+v", missing)
	}
	closed := o.Handle(protocol.Request{Kind: protocol.KindOpenFolder, Pack: pack, LibraryRoot: "/mnt/nas/stl_lib", Path: []string{"Anime"}})
	if closed.OK || closed.Error != protocol.ErrNotFound || closed.Detail != gone+" - the library's folder is not there: is its share open on this computer?" {
		t.Errorf("a share that is not open: %+v", closed)
	}
	// A share the desktop opened, and can open again: share_closed, which
	// the helper follows with Open the share.
	libraries[1].Share = "smb://tower/software"
	reopenable := o.Handle(protocol.Request{Kind: protocol.KindOpenFolder, Pack: pack, LibraryRoot: "/mnt/nas/stl_lib", Path: []string{"Anime"}})
	if reopenable.OK || reopenable.Error != protocol.ErrShareClosed ||
		reopenable.Detail != gone+" - its share, smb://tower/software, is not open on this computer" {
		t.Errorf("a share the desktop can open again: %+v", reopenable)
	}
}
