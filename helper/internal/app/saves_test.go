package app

import (
	"reflect"
	"sync"
	"testing"
	"time"

	"omnichest3d/helper/internal/activity"
	"omnichest3d/helper/internal/config"
	"omnichest3d/helper/internal/printers"
	"omnichest3d/helper/internal/relay"
)

// savingApp is an App with what saving its settings needs, not started.
func savingApp(t *testing.T) (*App, *config.Store) {
	t.Helper()
	store := openStore(t)
	desk := newFakeDesktop()
	a := &App{store: store, log: discardLog(), desk: desk, tray: desk.tray, ask: desk.ask,
		platform: desk.Platform(), ui: make(chan func(), 1)}
	a.loop = relay.New(a.currentClient, a.state_, nil, a)
	a.printers = printers.New(a.currentClient, a.log)
	a.activity = activity.New(a.currentClient, a.log)
	return a, store
}

// TestSavesAtOnceLeaveTheFileAsTheSettingsAre: three settings saves on
// three goroutines, the person's choice of a library's folder beside a
// newer helper told and the failures told. Each writer copied the
// settings, let them go and then wrote its copy, so two could reach the
// file in the other order: config.json kept the older copy while memory
// held the newer, in 121 of 2,000 rounds of two.
func TestSavesAtOnceLeaveTheFileAsTheSettingsAre(t *testing.T) {
	const rounds = 200
	for round := 0; round < rounds; round++ {
		a, store := savingApp(t)
		var wg sync.WaitGroup
		wg.Add(3)
		go func() {
			defer wg.Done()
			a.saveConfig(func(c *config.Config) {
				c.SetLibrary(config.Library{ServerRoot: "/mnt/models", Label: "Models", Path: "/media/models"})
			})
		}()
		go func() {
			defer wg.Done()
			a.rememberUpdateNotified("0.1.6+abcdef0")
		}()
		go func() {
			defer wg.Done()
			a.rememberTold([]string{"a failure"}, []string{"a warning"}, nil)
		}()
		wg.Wait()
		file, err := store.Load()
		if err != nil {
			t.Fatal(err)
		}
		if memory := a.config(); !reflect.DeepEqual(file, memory) {
			t.Fatalf("round %d: config.json holds\n%+v\nwhile the settings are\n%+v", round, file, memory)
		}
	}
}

// TestASaveDoesNotWaitForTheUpdatesDownload: the saves wait for one
// another, not for every write to the settings folder. The update's
// download is one (updateItself) and takes as long as it takes; a save
// made meanwhile, from the menu or a wait's answer, is written at once.
func TestASaveDoesNotWaitForTheUpdatesDownload(t *testing.T) {
	a, store := savingApp(t)
	downloading, finish := make(chan struct{}), make(chan struct{})
	finished := make(chan error, 1)
	go func() {
		finished <- a.write(func() error {
			close(downloading)
			<-finish
			return nil
		})
	}()
	<-downloading
	told := make(chan bool, 1)
	go func() { told <- a.rememberUpdateNotified("0.1.6+abcdef0") }()
	select {
	case isNew := <-told:
		if !isNew {
			t.Error("a newer helper was not told as new")
		}
	case <-time.After(5 * time.Second):
		t.Fatal("the save waited for the download")
	}
	if file, err := store.Load(); err != nil || file.NotifiedUpdate != "0.1.6+abcdef0" {
		t.Errorf("config.json holds %+v (%v)", file, err)
	}
	close(finish)
	if err := <-finished; err != nil {
		t.Error(err)
	}
}

// TestASaveThatChangesNothingWritesNothing: what was told, told again,
// is not saved again, and says it is not new.
func TestASaveThatChangesNothingWritesNothing(t *testing.T) {
	a, store := savingApp(t)
	if !a.rememberUpdateNotified("0.1.6+abcdef0") {
		t.Fatal("the first time was not new")
	}
	a.rememberTold([]string{"a failure"}, nil, nil)
	// The file is set apart from memory, so a save would show.
	if err := store.Save(config.Config{}); err != nil {
		t.Fatal(err)
	}
	apart, err := store.Load()
	if err != nil {
		t.Fatal(err)
	}
	if a.rememberUpdateNotified("0.1.6+abcdef0") {
		t.Error("the same build was told as new twice")
	}
	a.rememberTold([]string{"a failure"}, nil, nil)
	if file, err := store.Load(); err != nil || !reflect.DeepEqual(file, apart) {
		t.Errorf("a save that changed nothing wrote %+v (%v)", file, err)
	}
}
