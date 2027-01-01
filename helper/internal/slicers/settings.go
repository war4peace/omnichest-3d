package slicers

import (
	"regexp"
	"strconv"
	"strings"

	"omnichest3d/helper/internal/winpath"
)

// Custom is a slicer the user added by hand, for a program this helper
// does not know. The server never sends one of these; they only ever
// come from the file picker in the tray menu.
type Custom struct {
	ID           string   `json:"id"`
	Name         string   `json:"name"`
	Program      string   `json:"program"`
	Technologies []string `json:"technologies"`
	Formats      []string `json:"formats"`
}

// Settings are the user's choices, stored in the helper's config.
type Settings struct {
	// Disabled holds the ids that are not reported to the server.
	Disabled []string `json:"disabled,omitempty"`
	// Chosen picks one installation where several are installed, by
	// program path.
	Chosen map[string]string `json:"chosen,omitempty"`
	Custom []Custom          `json:"custom,omitempty"`
}

// Slicer is one entry as the tray shows it and the server hears about it.
type Slicer struct {
	ID      string
	Name    string
	Version string
	Program string
	// AppID is set for a Microsoft Store install: it is started by this
	// id, with Args and the file as its command line, never by Program.
	// On Linux it is a Flatpak's id or a Snap's name (Found.AppID).
	AppID string
	// Form and Sandbox are a Linux install's (Found).
	Form         string
	Sandbox      string
	Args         []string
	Formats      []string
	Technologies []string
	Custom       bool
	Enabled      bool
	// Alternatives are the other installations of the same slicer.
	Alternatives []Found
}

// Label is how the tray names it: on Linux with its form, "PrusaSlicer
// 2.9.7, Flathub", which tells two installs of one slicer apart.
func (s Slicer) Label() string {
	label := s.Name
	if s.Version != "" {
		label += " " + s.Version
	}
	if s.Form != "" {
		label += ", " + s.Form
	}
	return label
}

// Active turns what was found, plus the user's choices, into the list
// the tray shows and the helper reports: one entry per slicer, then the
// custom ones.
func Active(found []Found, settings Settings) []Slicer {
	byRecipe := map[string][]Found{}
	order := []string{}
	for _, f := range found {
		if _, seen := byRecipe[f.RecipeID]; !seen {
			order = append(order, f.RecipeID)
		}
		byRecipe[f.RecipeID] = append(byRecipe[f.RecipeID], f)
	}
	var out []Slicer
	for _, id := range order {
		installs := byRecipe[id]
		recipe, ok := RecipeByID(id)
		if !ok {
			continue
		}
		pick := installs[0]
		if chosen, ok := settings.Chosen[id]; ok {
			for _, install := range installs {
				if winpath.Equal(install.Program, chosen) {
					pick = install
					break
				}
			}
		}
		out = append(out, Slicer{
			ID:           recipe.ID,
			Name:         recipe.Name,
			Version:      pick.Version,
			Program:      pick.Program,
			AppID:        pick.AppID,
			Form:         pick.Form,
			Sandbox:      pick.Sandbox,
			Args:         append([]string{}, recipe.Args...),
			Formats:      append([]string{}, recipe.Formats...),
			Technologies: append([]string{}, recipe.Technologies...),
			Enabled:      !settings.isDisabled(recipe.ID),
			Alternatives: installs,
		})
		if viewer := recipe.Viewer; viewer != nil {
			out = append(out, Slicer{
				ID:           viewer.ID,
				Name:         viewer.Name,
				Version:      pick.Version,
				Program:      pick.Program,
				AppID:        pick.AppID,
				Form:         pick.Form,
				Sandbox:      pick.Sandbox,
				Args:         append([]string{}, viewer.Args...),
				Formats:      append([]string{}, viewer.Formats...),
				Technologies: append([]string{}, recipe.Technologies...),
				Enabled:      !settings.isDisabled(viewer.ID),
			})
		}
	}
	for _, custom := range settings.Custom {
		out = append(out, Slicer{
			ID:           custom.ID,
			Name:         custom.Name,
			Program:      custom.Program,
			Formats:      append([]string{}, custom.Formats...),
			Technologies: append([]string{}, custom.Technologies...),
			Custom:       true,
			Enabled:      !settings.isDisabled(custom.ID),
		})
	}
	return out
}

func (s Settings) isDisabled(id string) bool {
	for _, disabled := range s.Disabled {
		if disabled == id {
			return true
		}
	}
	return false
}

// SetEnabled records that an id is reported, or is not.
func (s Settings) SetEnabled(id string, enabled bool) Settings {
	kept := make([]string, 0, len(s.Disabled))
	for _, disabled := range s.Disabled {
		if disabled != id {
			kept = append(kept, disabled)
		}
	}
	if !enabled {
		kept = append(kept, id)
	}
	s.Disabled = kept
	return s
}

// Choose records which installation of a slicer to use.
func (s Settings) Choose(recipeID, program string) Settings {
	chosen := map[string]string{}
	for k, v := range s.Chosen {
		chosen[k] = v
	}
	chosen[recipeID] = program
	s.Chosen = chosen
	return s
}

// RemoveCustom drops a slicer the user added.
func (s Settings) RemoveCustom(id string) Settings {
	kept := make([]Custom, 0, len(s.Custom))
	for _, custom := range s.Custom {
		if custom.ID != id {
			kept = append(kept, custom)
		}
	}
	s.Custom = kept
	return s.SetEnabled(id, true)
}

var slugUnsafe = regexp.MustCompile(`[^a-z0-9]+`)

// Runnable reports whether a program is one Windows will start AS
// ITSELF: Windows' answer to opener.Files' IsProgram.
//
// "Add a slicer…" relies on the file dialog's *.exe filter, which a
// typed name walks straight past. Point it at a .cmd or a .bat and
// CreateProcessW starts the command interpreter instead, which parses
// the command line again by its own rules - and the model's name is on
// that command line.
//
// Not exploitable today only by accident: winpath.CheckSegment refuses
// a `"` in a name for other reasons, and the one trick that works
// without a quote needs a `:`, which it also refuses. That is not a
// rule this program should rest on.
func Runnable(program string) bool {
	return winpath.Ext(program) == "exe"
}

// NewCustom builds a custom slicer with an id the server accepts
// (lower case, digits, and . _ -), unique among those already there.
// Whether `program` is a program at all is the platform's to say, and is
// asked first (opener.Files' IsProgram).
func NewCustom(name, program, technology string, formats []string, existing []Custom) Custom {
	slug := strings.Trim(slugUnsafe.ReplaceAllString(strings.ToLower(name), "-"), "-")
	if slug == "" {
		slug = strings.Trim(slugUnsafe.ReplaceAllString(strings.ToLower(winpath.Base(program)), "-"), "-")
	}
	if slug == "" {
		slug = "slicer"
	}
	if len(slug) > 40 {
		slug = strings.Trim(slug[:40], "-")
	}
	id := "custom-" + slug
	taken := map[string]bool{}
	for _, custom := range existing {
		taken[custom.ID] = true
	}
	for _, recipe := range Recipes {
		taken[recipe.ID] = true
		if recipe.Viewer != nil {
			taken[recipe.Viewer.ID] = true
		}
	}
	for n := 2; taken[id]; n++ {
		id = "custom-" + slug + "-" + strconv.Itoa(n)
	}
	if formats == nil {
		formats = FormatsFor(technology)
	}
	return Custom{
		ID:           id,
		Name:         strings.TrimSpace(name),
		Program:      program,
		Technologies: []string{technology},
		Formats:      formats,
	}
}
