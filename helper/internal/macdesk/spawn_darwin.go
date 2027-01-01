//go:build darwin

package macdesk

/*
#include <dlfcn.h>
#include <fcntl.h>
#include <spawn.h>
#include <stdlib.h>

// Starts argv[0] with `argv` and `envp`: in `dir` when it is not empty,
// in a session of its own, with nothing to read and nowhere to write,
// and answering for itself to macOS's privacy questions where macOS can
// be told so (`*disclaimed`). The new process's id, or minus the error.
static int omnichestSpawn(char **argv, char **envp, const char *dir, int *disclaimed) {
	posix_spawnattr_t attr;
	posix_spawn_file_actions_t actions;
	int err = posix_spawnattr_init(&attr);
	if (err != 0) {
		return -err;
	}
	err = posix_spawn_file_actions_init(&actions);
	if (err != 0) {
		posix_spawnattr_destroy(&attr);
		return -err;
	}
	posix_spawnattr_setflags(&attr, POSIX_SPAWN_SETSID);
	int (*disclaim)(posix_spawnattr_t *, int) =
		(int (*)(posix_spawnattr_t *, int))dlsym(RTLD_DEFAULT, "responsibility_spawnattrs_setdisclaim");
	*disclaimed = disclaim != NULL && disclaim(&attr, 1) == 0;
	posix_spawn_file_actions_addopen(&actions, 0, "/dev/null", O_RDONLY, 0);
	posix_spawn_file_actions_addopen(&actions, 1, "/dev/null", O_WRONLY, 0);
	posix_spawn_file_actions_addopen(&actions, 2, "/dev/null", O_WRONLY, 0);
	if (dir != NULL && dir[0] != 0) {
		posix_spawn_file_actions_addchdir_np(&actions, dir);
	}
	pid_t pid = 0;
	err = posix_spawn(&pid, argv[0], &actions, &attr, argv, envp);
	posix_spawn_file_actions_destroy(&actions);
	posix_spawnattr_destroy(&attr);
	return err != 0 ? -err : (int)pid;
}
*/
import "C"

import (
	"errors"
	"log/slog"
	"os"
	"sync"
	"syscall"
	"unsafe"
)

// Who macOS asks. A program the helper starts is the helper's, to macOS's
// privacy questions: a slicer `open` hands a model on a share to was given it
// as the helper's, and macOS asked whether "OmniChest 3D Helper" may access
// files on a network volume - again after every update, for an app signed the
// basic way. Started as answering for itself, the slicer is asked instead, by
// its own name, once: its maker's signature keeps the answer through its
// updates and the helper's. Measured on the test Mac, with Bambu Studio and a
// test app: the test app asked, and on Don't Allow Bambu Studio asked too;
// started answering for itself, only Bambu Studio asked, and after Allow a
// new build of the test app opened another model with no question. macOS
// offers this through a function of its own, which Chromium and Apple's
// debugger use too; if a macOS ever lacks it, programs start as the helper's.

// warnOnce logs, once, that macOS could not be told.
var warnOnce sync.Once

// spawn starts `program` with `args`, in `dir` when it is not "", on its
// own: a session of its own, so it outlives the helper and a signal to
// the helper is not one to it, and waited for off to the side, so it is
// not left a zombie when it ends.
func spawn(program string, args []string, dir string) error {
	_, err := spawnWatched(program, args, dir)
	return err
}

// spawnWatched is spawn for a caller that wants to know how the program
// ended: nil, or what went wrong, once it has.
func spawnWatched(program string, args []string, dir string) (<-chan error, error) {
	argv := cStrings(append([]string{program}, args...))
	defer freeStrings(argv)
	envp := cStrings(os.Environ())
	defer freeStrings(envp)
	var cdir *C.char
	if dir != "" {
		cdir = C.CString(dir)
		defer C.free(unsafe.Pointer(cdir))
	}
	var disclaimed C.int
	pid := C.omnichestSpawn(&argv[0], &envp[0], cdir, &disclaimed)
	if pid < 0 {
		return nil, syscall.Errno(-pid)
	}
	if disclaimed == 0 {
		warnOnce.Do(func() {
			slog.Warn("macOS could not be told that a program the helper starts answers for itself")
		})
	}
	how := make(chan error, 1)
	go func() {
		process, err := os.FindProcess(int(pid))
		if err != nil {
			return
		}
		state, err := process.Wait()
		if err == nil && !state.Success() {
			err = errors.New(state.String())
		}
		how <- err
	}()
	return how, nil
}

// cStrings is `list` as C strings, with the NULL a C list ends in.
func cStrings(list []string) []*C.char {
	out := make([]*C.char, len(list)+1)
	for i, s := range list {
		out[i] = C.CString(s)
	}
	return out
}

func freeStrings(list []*C.char) {
	for _, s := range list {
		if s != nil {
			C.free(unsafe.Pointer(s))
		}
	}
}
