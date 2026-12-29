package slicers

import (
	"fmt"
	"sort"
	"strings"
)

// A Linux desktop says which slicers it has in other places than Windows
// does - desktop entries, Flatpak, Snap, AppImages in the folders people
// keep them in - and linuxdesk reads them. What is a slicer, and which,
// is decided here, by the recipes, as Detect decides it on Windows.

// RecipeForEntry is the slicer a desktop entry called `name` starts: its
// Name= whole, as Match takes an uninstall entry's, or one of the names
// measured on Linux.
func RecipeForEntry(name string) (Recipe, bool) {
	name = strings.TrimSpace(name)
	if name == "" {
		return Recipe{}, false
	}
	for _, recipe := range Recipes {
		if recipe.Exclude != nil && recipe.Exclude.MatchString(name) {
			continue
		}
		if recipe.Match.MatchString(name) {
			return recipe, true
		}
		for _, entry := range recipe.Linux.Entries {
			if strings.EqualFold(entry, name) {
				return recipe, true
			}
		}
	}
	return Recipe{}, false
}

// RecipeForAppImage is the slicer an AppImage called `fileName` is.
func RecipeForAppImage(fileName string) (Recipe, bool) {
	for _, recipe := range Recipes {
		if recipe.Linux.AppImage != nil && recipe.Linux.AppImage.MatchString(fileName) {
			return recipe, true
		}
	}
	return Recipe{}, false
}

// AppImageVersion is the version in an AppImage's file name: the group
// the recipe's AppImage pattern names "version", where it has one and
// the name matches it, and otherwise the first dotted number. SuperSlicer
// needs the group: "SuperSlicer-ubuntu_20.04-2.5.59.13.AppImage" is
// 2.5.59.13, not 20.04.
func (l Linux) AppImageVersion(fileName string) string {
	if l.AppImage != nil {
		if group := l.AppImage.SubexpIndex("version"); group > 0 {
			if match := l.AppImage.FindStringSubmatch(fileName); match != nil {
				return match[group]
			}
		}
	}
	return VersionIn(fileName)
}

// VersionIn is the first dotted number in `text`: "2.9.6" from Ubuntu's
// "2.9.6+dfsg-1build1", Flathub's "2.9.1 Public Release" and an
// AppImage's name.
func VersionIn(text string) string {
	return versionInText.FindString(text)
}

// Gather orders what a Linux desktop was found to have as Detect orders
// Windows': by recipe, each one's installs newest first, one per program
// and app id - an AppImage named by its own entry and found in its
// folder is one install, the higher version kept - and a version older
// than a recipe's MinMajor passed over, with the reason.
func Gather(found []Found) ([]Found, []Skipped) {
	var out []Found
	var skipped []Skipped
	for _, recipe := range Recipes {
		byInstall := map[string]Found{}
		var order []string
		for _, f := range found {
			if f.RecipeID != recipe.ID {
				continue
			}
			key := f.Program + "\x00" + f.AppID
			existing, seen := byInstall[key]
			if !seen {
				order = append(order, key)
			}
			if !seen || compareVersions(f.Version, existing.Version) > 0 {
				byInstall[key] = f
			}
		}
		var installs []Found
		for _, key := range order {
			f := byInstall[key]
			if recipe.MinMajor > 0 && major(f.Version) < recipe.MinMajor {
				skipped = append(skipped, Skipped{Recipe: recipe.Name, Where: f.From,
					Why: fmt.Sprintf("version %s is older than %d, a different program under the same name", f.Version, recipe.MinMajor)})
				continue
			}
			installs = append(installs, f)
		}
		sort.SliceStable(installs, func(i, j int) bool {
			return compareVersions(installs[i].Version, installs[j].Version) > 0
		})
		out = append(out, installs...)
	}
	return out, skipped
}
