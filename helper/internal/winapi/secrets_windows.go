//go:build windows

package winapi

import (
	"errors"
	"unsafe"

	"golang.org/x/sys/windows"
)

// entropy ties a sealed key to this program as well as to this user, so
// another program running as the same user cannot simply unseal it.
var entropy = []byte("OmniChest 3D helper key v1")

// Secrets seals the API key with DPAPI, for the logged-in user on this
// computer only. Nothing else can read it, and it does not survive being
// copied to another machine - which is right: a key belongs to one
// paired computer.
type Secrets struct{}

// Protect seals a value.
func (Secrets) Protect(plain []byte) ([]byte, error) {
	in := blob(plain)
	extra := blob(entropy)
	var out windows.DataBlob
	if err := windows.CryptProtectData(&in, nil, &extra, 0, nil, windows.CRYPTPROTECT_UI_FORBIDDEN, &out); err != nil {
		return nil, err
	}
	defer windows.LocalFree(windows.Handle(unsafe.Pointer(out.Data)))
	return copyBlob(out), nil
}

// Unprotect opens one again. It fails on another computer, under
// another account, or after an administrator has reset the password -
// and the helper treats that as "not paired" rather than as an error to
// argue with.
func (Secrets) Unprotect(sealed []byte) ([]byte, error) {
	if len(sealed) == 0 {
		return nil, errors.New("nothing to unseal")
	}
	in := blob(sealed)
	extra := blob(entropy)
	var out windows.DataBlob
	if err := windows.CryptUnprotectData(&in, nil, &extra, 0, nil, windows.CRYPTPROTECT_UI_FORBIDDEN, &out); err != nil {
		return nil, err
	}
	defer windows.LocalFree(windows.Handle(unsafe.Pointer(out.Data)))
	return copyBlob(out), nil
}

func blob(data []byte) windows.DataBlob {
	if len(data) == 0 {
		return windows.DataBlob{}
	}
	return windows.DataBlob{Size: uint32(len(data)), Data: &data[0]}
}

func copyBlob(b windows.DataBlob) []byte {
	if b.Size == 0 || b.Data == nil {
		return nil
	}
	out := make([]byte, b.Size)
	copy(out, unsafe.Slice(b.Data, b.Size))
	return out
}
