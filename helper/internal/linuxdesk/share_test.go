package linuxdesk

import (
	"testing"

	netshare "omnichest3d/helper/internal/share"
)

func TestAFolderSaysWhichShareTheDesktopOpened(t *testing.T) {
	const run = "/run/user/1000"
	for _, c := range []struct{ folder, address, root string }{
		// GNOME's Files, through gvfs: the share's names in lower case.
		{run + "/gvfs/smb-share:server=tower,share=software/3DPrinting/Models",
			"smb://tower/software", run + "/gvfs/smb-share:server=tower,share=software"},
		{run + "/gvfs/smb-share:domain=WORKGROUP,server=tower,share=3d%20prints,user=editor/Models",
			"smb://tower/3d prints", run + "/gvfs/smb-share:domain=WORKGROUP,server=tower,share=3d%20prints,user=editor"},
		// Plasma's Dolphin, through kio-fuse, with a user or without.
		{run + "/kio-fuse-wKnaow/smb/tower/Software/3DPrinting/Models",
			"smb://tower/Software", run + "/kio-fuse-wKnaow/smb/tower/Software"},
		{run + "/kio-fuse-AbCdEf/smb/editor@tower/Software/3DPrinting",
			"smb://tower/Software", run + "/kio-fuse-AbCdEf/smb/editor@tower/Software"},
		// The share's own folder is on it too.
		{run + "/kio-fuse-AbCdEf/smb/tower/Software", "smb://tower/Software", run + "/kio-fuse-AbCdEf/smb/tower/Software"},
		// Anything else is no share the desktop can open again: a kernel
		// mount, a home folder, gvfs's NFS, kio-fuse's other protocols,
		// another account's runtime folder, a folder that only looks it.
		{"/mnt/tower-software/3DPrinting/Models", "", ""},
		{"/home/workbench/Models", "", ""},
		{run + "/gvfs/nfs:host=tower,prefix=%2Fmnt%2Fuser%2FSoftware/Models", "", ""},
		{run + "/kio-fuse-AbCdEf/sftp/tower/Software", "", ""},
		{"/run/user/1001/gvfs/smb-share:server=tower,share=software", "", ""},
		{run + "/gvfs", "", ""},
		{run + "/gvfs-like/smb-share:server=tower,share=software", "", ""},
	} {
		address, root := shareOf(run, c.folder)
		if address != c.address || root != c.root {
			t.Errorf("shareOf(%q) = %q, %q; want %q, %q", c.folder, address, root, c.address, c.root)
		}
	}
	if address, _ := shareOf("", run+"/gvfs/smb-share:server=tower,share=software"); address != "" {
		t.Error("with no runtime folder, no share")
	}
}

func TestTheShareOpenedIsFoundAmongGvfsFolders(t *testing.T) {
	want := netshare.Address{Server: "tower", Name: "Software"}
	names := []string{"smb-share:server=tower,share=media", "nfs:host=tower,prefix=%2Fmnt", "smb-share:server=tower,share=software"}
	if got := gvfsFolderFor("/run/user/1000/gvfs", names, want); got != "/run/user/1000/gvfs/smb-share:server=tower,share=software" {
		t.Errorf("found %q", got)
	}
	if got := gvfsFolderFor("/run/user/1000/gvfs", names[:2], want); got != "" {
		t.Errorf("found %q in shares that are not it", got)
	}
	if _, ok := gvfsShare("smb-share:server=tower"); ok {
		t.Error("a name with no share is no share")
	}
}

func TestOnlyTheShareItselfAsDolphinEntersItCounts(t *testing.T) {
	want := netshare.Address{Server: "tower", Name: "Software"}
	for address, is := range map[string]bool{
		"smb://editor@tower/Software":   true,
		"smb://tower/Software":          true,
		"smb://TOWER/software/":         true,
		"smb://editor@tower/Software/x": false,
		"smb://editor@tower/Media":      false,
		"smb://editor@nas/Software":     false,
		"smb://tower:445/Software":      false,
		"sftp://tower/Software":         false,
		"smb://tower/":                  false,
		"trash:/":                       false,
		"":                              false,
	} {
		if got := enteredShare(address, want); got != is {
			t.Errorf("enteredShare(%q) = %v, want %v", address, got, is)
		}
	}
}
