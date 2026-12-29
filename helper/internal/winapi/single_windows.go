//go:build windows

package winapi

import (
	"os"
	"strconv"
	"strings"
	"time"

	"golang.org/x/sys/windows"
)

const (
	mutexName = `Local\OmniChest3DHelper`
	quitName  = `Local\OmniChest3DHelperQuit`
)

// Single is the claim that this is the one running helper.
type Single struct{ handle windows.Handle }

// ClaimSingleInstance takes the name only one helper may hold. `taken`
// is true when another copy already has it.
func ClaimSingleInstance() (*Single, bool, error) {
	handle, err := windows.CreateMutex(nil, false, utf16(mutexName))
	if err == windows.ERROR_ALREADY_EXISTS {
		// The handle is valid even then, and closing it is how the claim
		// is given back.
		windows.CloseHandle(handle)
		return nil, true, nil
	}
	if err != nil && handle == 0 {
		return nil, false, err
	}
	return &Single{handle: handle}, false, nil
}

// Release gives the claim back.
func (s *Single) Release() {
	if s != nil && s.handle != 0 {
		windows.CloseHandle(s.handle)
		s.handle = 0
	}
}

// ListenForQuit calls `quit` when another copy of the helper asks this
// one to stop, which is how an update replaces a running helper.
func ListenForQuit(quit func()) (func(), error) {
	event, err := windows.CreateEvent(nil, 1, 0, utf16(quitName))
	if err != nil && event == 0 {
		return func() {}, err
	}
	done := make(chan struct{})
	go func() {
		for {
			state, err := windows.WaitForSingleObject(event, 500)
			select {
			case <-done:
				return
			default:
			}
			if err != nil {
				return
			}
			if state == windows.WAIT_OBJECT_0 {
				quit()
				return
			}
		}
	}()
	return func() {
		close(done)
		windows.CloseHandle(event)
	}, nil
}

// AskRunningToQuit signals whatever copy is running to stop. It reports
// whether there was one to ask.
func AskRunningToQuit() bool {
	event, err := windows.OpenEvent(windows.EVENT_MODIFY_STATE, false, utf16(quitName))
	if err != nil {
		return false
	}
	defer windows.CloseHandle(event)
	return windows.SetEvent(event) == nil
}

// WritePID records this process, so an update can wait for it to end.
func WritePID(path string) error {
	return os.WriteFile(path, []byte(strconv.Itoa(os.Getpid())), 0o600)
}

// ReadPID reads it back.
func ReadPID(path string) int {
	data, err := os.ReadFile(path)
	if err != nil {
		return 0
	}
	pid, err := strconv.Atoi(strings.TrimSpace(string(data)))
	if err != nil {
		return 0
	}
	return pid
}

// WaitForExit waits for a process to end, but only if it really is the
// helper: process numbers are reused, and waiting on a stranger would
// be a hang at best.
func WaitForExit(pid int, programName string, timeout time.Duration) bool {
	if pid <= 0 {
		return true
	}
	handle, err := windows.OpenProcess(windows.SYNCHRONIZE|windows.PROCESS_QUERY_LIMITED_INFORMATION, false, uint32(pid))
	if err != nil {
		return true // it is not running at all
	}
	defer windows.CloseHandle(handle)
	if name := processImageName(handle); name != "" && !strings.EqualFold(baseName(name), programName) {
		return true // the number belongs to something else now
	}
	state, err := windows.WaitForSingleObject(handle, uint32(timeout/time.Millisecond))
	return err == nil && state == windows.WAIT_OBJECT_0
}

func processImageName(handle windows.Handle) string {
	buffer := make([]uint16, windows.MAX_PATH)
	size := uint32(len(buffer))
	if err := windows.QueryFullProcessImageName(handle, 0, &buffer[0], &size); err != nil {
		return ""
	}
	return windows.UTF16ToString(buffer[:size])
}
