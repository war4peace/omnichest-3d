package macdesk

import (
	"strconv"
	"testing"
)

// A click on a notification does what it was shown to do; one shown with
// none of its own does the tray's, as on Windows and Linux.
func TestAClickedNotificationDoesWhatItWasShownFor(t *testing.T) {
	var did []string
	book := &noticeBook{}
	book.setPlain(func() { did = append(did, "the Computers page") })
	update := book.add(func() { did = append(did, "update") })
	plain := book.add(nil)
	if update == plain {
		t.Fatalf("two notifications shown as %s", update)
	}
	book.clicked(plain)()
	book.clicked(update)()
	book.clicked(update)()
	if len(did) != 3 || did[0] != "the Computers page" || did[1] != "update" || did[2] != "update" {
		t.Errorf("did %v", did)
	}
}

// One the helper did not show in this run, still in Notification Center
// from before it started again, does nothing, and nor does one long past.
func TestANotificationNotShownNowDoesNothing(t *testing.T) {
	book := &noticeBook{}
	book.setPlain(func() {})
	if book.clicked("omnichest-1") != nil {
		t.Error("a notification from before this run did something")
	}
	first := book.add(func() {})
	for i := 0; i < noticesKept; i++ {
		book.add(nil)
	}
	if book.clicked(first) != nil {
		t.Errorf("the first of %d did something", noticesKept+1)
	}
	if book.clicked("omnichest-"+strconv.Itoa(noticesKept+1)) == nil {
		t.Error("the last shown does nothing")
	}
	if len(book.clicks) != noticesKept || len(book.order) != noticesKept {
		t.Errorf("kept %d clicks, %d in order", len(book.clicks), len(book.order))
	}
}

// Before the tray is running there is no plain click yet: nothing runs.
func TestAPlainNotificationBeforeTheTrayRunsDoesNothing(t *testing.T) {
	book := &noticeBook{}
	if book.clicked(book.add(nil)) != nil {
		t.Error("a plain notification did something before the tray ran")
	}
}
