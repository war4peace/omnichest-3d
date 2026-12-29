package linuxdesk

import (
	"bytes"
	"encoding/binary"
	"testing"

	"github.com/godbus/dbus/v5"
)

// px is fyne.io/systray's picture, as it puts it on the bus.
type px struct {
	W, H int
	Pix  []byte
}

// overTheBus is `pictures` as another program reads the item's
// IconPixmap: sent in a variant, as Properties.Get answers, and read
// back.
func overTheBus(t *testing.T, pictures []px) any {
	t.Helper()
	msg := &dbus.Message{
		Type: dbus.TypeMethodReply,
		Headers: map[dbus.HeaderField]dbus.Variant{
			dbus.FieldReplySerial: dbus.MakeVariant(uint32(1)),
			dbus.FieldSignature:   dbus.MakeVariant(dbus.ParseSignatureMust("v")),
		},
		Body: []any{dbus.MakeVariant(pictures)},
	}
	var wire bytes.Buffer
	if err := msg.EncodeTo(&wire, binary.LittleEndian); err != nil {
		t.Fatal(err)
	}
	back, err := dbus.DecodeMessage(&wire)
	if err != nil {
		t.Fatal(err)
	}
	return back.Body[0].(dbus.Variant).Value()
}

// TestAnEmptyTrayPictureIsToldFromARealOne: at a login under GNOME the
// helper's tray item was published with a picture of 0 by 0 pixels, and
// the top bar showed nothing; the tray sets it again until the bus shows
// one with pixels (republish).
func TestAnEmptyTrayPictureIsToldFromARealOne(t *testing.T) {
	if hasPixels(overTheBus(t, []px{{}})) {
		t.Error("the empty picture fyne.io/systray publishes was taken for a real one")
	}
	if !hasPixels(overTheBus(t, []px{{W: 2, H: 2, Pix: make([]byte, 16)}})) {
		t.Error("a 2 by 2 picture was not seen")
	}
	if hasPixels(overTheBus(t, []px{{W: 64, H: 64, Pix: make([]byte, 4)}})) {
		t.Error("a picture short of its bytes was taken for a real one")
	}
	if hasPixels(nil) || hasPixels("x") {
		t.Error("something that is no picture was taken for one")
	}
}
