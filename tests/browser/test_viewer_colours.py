"""The 3D view in a slicer project's colors, in a real browser: the Colors box
with the file's color templates, and the Plate box. What a pixel is drawn in
is read back from WebGL."""

from __future__ import annotations

import numpy as np
import pytest

from tests.browser.conftest import login
from omnichest3d import library_db
from omnichest3d.webui import mesh_export


def _drawn_colours(page, selector) -> dict[str, int]:
    """How many of a grid of pixels are drawn in each color."""
    return page.evaluate(
        """(sel) => {
          const v = document.querySelector(sel).viewer;
          const found = { red: 0, green: 0, blue: 0, orange: 0, gray: 0 };
          for (let i = 1; i < 30; i++) for (let j = 1; j < 30; j++) {
            const [r, g, b, a] = v.sample(i / 30, j / 30);
            if (a < 255) continue;
            if (r > 1.6 * g && b > 0.6 * g) found.red++;
            else if (r > 1.6 * g) found.orange++;
            else if (b > 1.6 * g && b > 1.6 * r) found.blue++;
            else if (g > 1.6 * r) found.green++;
            else if (Math.abs(r - g) < 12 && Math.abs(g - b) < 25) found.gray++;
          }
          return found;
        }""",
        selector,
    )


@pytest.mark.parametrize("where", ["row", "page"])
def test_a_project_is_drawn_in_its_colours_and_in_gray(browser, coloured_live_server, where):
    base, pack_id, model_id = coloured_live_server
    page = browser.new_page(viewport={"width": 1280, "height": 800})
    problems = []
    page.on("pageerror", lambda error: problems.append(str(error)))
    login(page, base)
    if where == "row":
        page.goto(f"{base}/packs/{pack_id}")
        page.click("button.row-view")
        root = ".modal .modal-body"
    else:
        page.goto(f"{base}/packs/{pack_id}/models/{model_id}/view")
        page.click("[data-viewer-start]")
        root = "#viewer-root"
    page.wait_for_selector(f'{root}[data-viewer-state="ready"]', timeout=30000)

    box = page.locator(f"{root} .viewer-colours select").first
    assert box.is_visible() and box.input_value() == "file"
    assert page.locator(f"{root} .viewer-swatches .colour-swatch").count() == 2
    # Four faces, one of them split in two.
    assert "5 triangles" in page.inner_text(f"{root} .viewer-stats")
    drawn = _drawn_colours(page, root)
    # A pixel on the edge between red and green is a mix of them.
    assert drawn["red"] > 3 and drawn["green"] > 3 and 5 * drawn["gray"] < drawn["red"] + drawn["green"], drawn

    box.select_option(label="Gray")
    drawn = _drawn_colours(page, root)
    assert drawn["gray"] > 10 and drawn["red"] == drawn["green"] == 0, drawn
    assert page.locator(f"{root} .viewer-swatches .colour-swatch").count() == 0

    # A turn builds the geometry again: the colors stay with their faces,
    # and gray stays gray.
    page.click(f"{root} .viewer-controls >> text=Turn Z")
    assert _drawn_colours(page, root)["red"] == 0
    box.select_option(label="As designed")
    drawn = _drawn_colours(page, root)
    assert drawn["red"] + drawn["green"] > 5 * drawn["gray"] + 10, drawn

    # The whole of it fits the window.
    if where == "row":
        assert page.evaluate(
            "() => { const p = document.querySelector('.modal-panel');"
            " return p.scrollHeight <= p.clientHeight && p.getBoundingClientRect().bottom <= window.innerHeight; }"
        )
    page.close()
    assert problems == []


def test_a_part_let_into_another_is_drawn_from_every_side(browser, layered_live_server):
    """Where two parts end in one plane, the later one shows, as it is
    printed, and not now one and now the other as the model turns."""
    base, pack_id, model_id = layered_live_server
    page = browser.new_page(viewport={"width": 1280, "height": 800})
    login(page, base)
    root = _open_view(page, base, pack_id, model_id, "page")
    seen = page.evaluate(
        """(sel) => {
          const v = document.querySelector(sel).viewer;
          v.controls.enableDamping = false;
          const away = v.camera.position.length();
          const red = () => {
            v.sample(0, 0);  // draws the frame
            const gl = v.renderer.getContext();
            const [width, height] = [gl.drawingBufferWidth, gl.drawingBufferHeight];
            const pixels = new Uint8Array(4 * width * height);
            gl.readPixels(0, 0, width, height, gl.RGBA, gl.UNSIGNED_BYTE, pixels);
            const found = new Set();
            for (let i = 0; i < pixels.length; i += 4) {
              if (pixels[i + 3] === 255 && pixels[i] > 1.6 * pixels[i + 1]) found.add(i);
            }
            return found;
          };
          const green = [...v.paints.values()].filter((material) => material.userData.filament === 2);
          const show = (on) => green.forEach((material) => { material.visible = on; });
          const seen = [];
          for (const [x, y, z] of [[-1, -1, -1], [-3, -1, -1], [-1, -4, -2], [-1, -2, -5], [-6, -1, -1]]) {
            v.camera.position.set(x, y, z).setLength(away);
            v.controls.update();
            const both = red();
            show(false);
            const alone = red();
            show(true);
            seen.push([alone.size, [...alone].filter((pixel) => !both.has(pixel)).length]);
          }
          return seen;
        }""",
        root,
    )
    # A pixel at the edge of the red part may mix with the green around it.
    assert all(alone > 2000 and lost <= alone * 0.02 for alone, lost in seen), seen
    page.close()


def test_a_model_without_colours_has_no_colors_box(browser, live_server):
    """Its mesh's spare bytes are not read: some programs write there."""
    base, pack_id, model_id = live_server
    page = browser.new_page()
    login(page, base)
    page.goto(f"{base}/packs/{pack_id}/models/{model_id}/view")
    page.click("[data-viewer-start]")
    page.wait_for_selector('#viewer-root[data-viewer-state="ready"]', timeout=30000)
    assert page.locator(".viewer-colours").count() == 0
    assert page.evaluate("() => document.getElementById('viewer-root').viewer.mesh.runs") is None
    page.close()


def _open_view(page, base, pack_id, model_id, where):
    """The model's 3D view, from its row or on its page; its element."""
    if where == "row":
        page.goto(f"{base}/packs/{pack_id}")
        page.click(f"#model-{model_id} button.row-view")
        root = ".modal .modal-body"
    else:
        page.goto(f"{base}/packs/{pack_id}/models/{model_id}/view")
        page.click("[data-viewer-start]")
        root = "#viewer-root"
    page.wait_for_selector(f'{root}[data-viewer-state="ready"]', timeout=30000)
    return root


def _mostly(drawn, *colours) -> bool:
    """Whether what is drawn is in `colours`, the mixed pixels on an edge
    aside, with some of each."""
    named = sum(drawn[colour] for colour in colours)
    return all(drawn[colour] > 3 for colour in colours) and named > 5 * (sum(drawn.values()) - named)


@pytest.mark.parametrize("where", ["row", "page"])
def test_the_colors_box_holds_the_file_s_templates(browser, plated_live_server, where):
    base, pack_id, model_id, _plain = plated_live_server
    page = browser.new_page(viewport={"width": 1280, "height": 800})
    problems = []
    page.on("pageerror", lambda error: problems.append(str(error)))
    login(page, base)
    root = _open_view(page, base, pack_id, model_id, where)
    box = page.locator(f"{root} .viewer-colours select").first
    swatches = page.locator(f"{root} .viewer-swatches .colour-swatch")
    page.wait_for_selector(f"{root} .viewer-colours optgroup", state="attached", timeout=10000)

    # The file's own colors first; a template named Gray is not the gray.
    assert box.input_value() == "file"
    assert box.locator("option").all_inner_texts() == ["As designed", "Gray", "Red + Green + Red", "Gray"]
    assert box.locator("optgroup").get_attribute("label") == "Color templates"
    assert swatches.count() == 3

    # One plate at a time: the two objects lie in one place. Plate 1 in the
    # first template: orange, and gray where it has no pick.
    plate = page.locator(f"{root} .viewer-colours select").nth(1)
    plate.select_option(label="Plate 1")
    box.select_option(index=1)
    assert _mostly(_drawn_colours(page, root), "orange", "gray")
    assert [swatch.get_attribute("title") for swatch in swatches.all()] == ["Shop Orange #FF7A1A", "No pick"]
    assert swatches.nth(1).get_attribute("class") == "colour-swatch is-none"

    box.select_option(index=2)
    assert _mostly(_drawn_colours(page, root), "red", "green")
    # Another plate keeps the template: the blue object is red in it.
    plate.select_option(label="Plate 3")
    assert _mostly(_drawn_colours(page, root), "red")
    box.select_option(index=3)
    assert _mostly(_drawn_colours(page, root), "gray") and swatches.count() == 0
    page.close()
    assert problems == []


@pytest.mark.parametrize("where", ["row", "page"])
def test_the_plate_box_shows_one_plate(browser, plated_live_server, where):
    base, pack_id, model_id, _plain = plated_live_server
    page = browser.new_page(viewport={"width": 1280, "height": 800})
    login(page, base)
    root = _open_view(page, base, pack_id, model_id, where)
    plate = page.locator(f"{root} .viewer-colours label", has_text="Plate:").locator("select")
    stats = f"{root} .viewer-stats"

    # All of them first; an empty plate is not offered.
    assert plate.input_value() == "0"
    assert plate.locator("option").all_inner_texts() == ["All plates", "Plate 1", "Plate 3"]
    assert "8 triangles" in page.inner_text(stats)

    plate.select_option(label="Plate 3")
    assert _mostly(_drawn_colours(page, root), "blue")
    assert page.locator(f"{root} .viewer-swatches .colour-swatch").count() == 1
    assert "4 triangles" in page.inner_text(stats)

    # A turn keeps the plate.
    page.click(f"{root} .viewer-controls >> text=Turn X")
    assert _mostly(_drawn_colours(page, root), "blue")

    plate.select_option(label="Plate 1")
    drawn = _drawn_colours(page, root)
    assert drawn["blue"] == 0 and drawn["green"] + drawn["red"] > 10, drawn
    assert page.locator(f"{root} .viewer-swatches .colour-swatch").count() == 2

    plate.select_option(label="All plates")
    assert page.locator(f"{root} .viewer-swatches .colour-swatch").count() == 3
    assert "8 triangles" in page.inner_text(stats)
    if where == "row":
        assert page.evaluate(
            "() => { const p = document.querySelector('.modal-panel');"
            " return p.scrollHeight <= p.clientHeight && p.getBoundingClientRect().bottom <= window.innerHeight; }"
        )
    page.close()


def test_a_gray_file_with_plates_has_the_plate_box_alone(browser, plated_live_server):
    base, pack_id, _painted, plain = plated_live_server
    page = browser.new_page(viewport={"width": 1280, "height": 800})
    login(page, base)
    root = _open_view(page, base, pack_id, plain, "row")
    boxes = page.locator(f"{root} .viewer-colours label:visible")
    assert [words.split("\n")[0].strip() for words in boxes.all_inner_texts()] == ["Plate:"]
    assert _mostly(_drawn_colours(page, root), "gray")
    boxes.locator("select").select_option(label="Plate 2")
    assert "8 triangles" in page.inner_text(f"{root} .viewer-stats")
    assert _mostly(_drawn_colours(page, root), "gray")
    page.close()


def test_a_template_deleted_under_the_view_leaves_its_colors_box(browser, plated_live_server):
    """On the model's page the templates are under the view: the box
    follows them, and the view shown in a deleted one goes back to the
    file's own colors."""
    base, pack_id, model_id, _plain = plated_live_server
    page = browser.new_page(viewport={"width": 1280, "height": 1000})
    login(page, base)
    root = _open_view(page, base, pack_id, model_id, "page")
    page.wait_for_selector(f"{root} .viewer-colours optgroup", state="attached", timeout=10000)
    box = page.locator(f"{root} .viewer-colours select").first
    box.select_option(label="Red + Green + Red")

    row = page.locator(".colour-template", has_text="Red + Green + Red")
    row.get_by_text("Delete…").click()
    page.locator(".colour-template-delete button").click()

    page.wait_for_function(
        "() => document.querySelectorAll('#viewer-root .viewer-colours optgroup option').length === 1"
    )
    assert box.input_value() == "file"
    page.locator(f"{root} .viewer-colours select").nth(1).select_option(label="Plate 3")
    assert _mostly(_drawn_colours(page, root), "blue")
    page.close()


# --- picking a color ---


def _picker(page, root, square=0):
    """Presses a color's square; the box that opens."""
    page.locator(f"{root} .viewer-swatches .colour-swatch").nth(square).click()
    page.wait_for_selector(f"{root} .viewer-picker")
    return page.locator(f"{root} .viewer-picker")


def _boxes(page, root):
    boxes = page.locator(f"{root} .viewer-colours select")
    return boxes.first, boxes.nth(1)


@pytest.mark.parametrize("where", ["row", "page"])
def test_a_viewer_picks_a_color_and_saves_it(browser, spooled_live_server, tmp_path, where):
    """A press on a square, any color from the wheel, a hex code or a
    filament, and Save as template; by a viewer account."""
    base, pack_id, model_id, _plain = spooled_live_server
    page = browser.new_page(viewport={"width": 1280, "height": 800})
    problems = []
    page.on("pageerror", lambda error: problems.append(str(error)))
    login(page, base)
    conn = library_db.connect(tmp_path / "config")
    with conn:
        conn.execute("UPDATE users SET role = 'viewer'")
    root = _open_view(page, base, pack_id, model_id, where)
    assert page.locator(f"{root} .viewer-controls").count() == 0
    colours, plates = _boxes(page, root)
    plates.select_option(label="Plate 3")  # the blue object alone

    picker = _picker(page, root)
    hex_code = picker.get_by_label("Hex code:")
    assert hex_code.input_value() == "#2040E0"
    # Beside the view, both in the window.
    view, box = page.locator(f"{root} canvas").first.bounding_box(), picker.bounding_box()
    assert view["x"] + view["width"] <= box["x"] and box["x"] + box["width"] <= 1280
    assert box["y"] >= 0 and box["y"] + box["height"] <= 800
    # The filaments, nearest first; nothing to save yet.
    page.wait_for_selector(f"{root} .viewer-picker-filaments button")
    names = picker.locator(".viewer-picker-filaments button span:nth-child(2)")
    assert names.first.inner_text() == "Bambu Lab Basic Blue" and names.count() == 3
    save = picker.get_by_role("button", name="Save as template")
    assert save.is_disabled()

    hex_code.fill("00b040")
    assert _mostly(_drawn_colours(page, root), "green")
    assert colours.locator("option:checked").inner_text() == "Your colors"
    # The wheel's rim at the right is red.
    wheel = picker.locator("canvas").bounding_box()
    page.mouse.click(wheel["x"] + wheel["width"] - 6, wheel["y"] + wheel["height"] / 2)
    assert _mostly(_drawn_colours(page, root), "red")
    assert hex_code.input_value().startswith("#")

    picker.get_by_label("Search your Filament Manager").fill("petg orange")
    page.wait_for_function(
        "() => document.querySelectorAll('.viewer-picker-filaments button').length === 1"
    )
    names.first.click()
    assert _mostly(_drawn_colours(page, root), "orange")
    square = page.locator(f"{root} .viewer-swatches .colour-swatch").first
    assert square.get_attribute("title") == "Bambu Lab Basic Orange #FF7A1A"

    picker.get_by_label("Template name:").fill("For Ana")
    save.click()
    picker.get_by_text("Saved as a template.").wait_for()
    assert colours.locator("option:checked").inner_text() == "For Ana"
    assert "Your colors" not in colours.locator("option").all_inner_texts() and save.is_disabled()
    assert _mostly(_drawn_colours(page, root), "orange")
    template, picks = library_db.colour_templates(conn, model_id)[-1]
    assert template["name"] == "For Ana" and template["made_by"] is not None
    assert [(pick.filament_id, pick.colours) for pick in picks] == [
        (None, "00B040:1"), (None, "E01818:1"), (1, "FF7A1A:1"),
    ]
    if where == "page":
        page.locator(".colour-template", has_text="For Ana").wait_for()
    page.close()
    conn.close()
    assert problems == []


def test_escape_closes_the_color_box_before_the_view(browser, plated_live_server):
    base, pack_id, model_id, _plain = plated_live_server
    page = browser.new_page(viewport={"width": 1280, "height": 800})
    login(page, base)
    root = _open_view(page, base, pack_id, model_id, "row")
    colours, plates = _boxes(page, root)

    picker = _picker(page, root)
    # No Spoolman: said, with nothing to search in.
    picker.get_by_text("No Spoolman is connected").wait_for()
    assert not picker.locator("input[type=search]").is_visible()
    page.keyboard.press("Escape")
    assert picker.count() == 0 and page.locator(".modal").count() == 1
    assert page.evaluate("() => document.activeElement.dataset.filament") == "1"

    # Its square closes it too, and so does what takes the square away.
    _picker(page, root)
    page.locator(f"{root} .viewer-swatches .colour-swatch").first.click()
    assert picker.count() == 0
    _picker(page, root)
    colours.select_option(value="gray")
    assert picker.count() == 0
    colours.select_option(value="file")
    _picker(page, root)
    plates.select_option(label="Plate 3")
    assert picker.count() == 0
    page.keyboard.press("Escape")
    page.wait_for_selector(".modal", state="detached")
    page.close()


def test_your_colors_start_from_what_is_shown_and_go_back(browser, plated_live_server, tmp_path):
    """A template changed in one color keeps the rest, its missing pick
    too; Back to the file's color undoes one; brightness down to black and
    up again keeps the color."""
    base, pack_id, model_id, _plain = plated_live_server
    page = browser.new_page(viewport={"width": 1280, "height": 800})
    login(page, base)
    root = _open_view(page, base, pack_id, model_id, "row")
    page.wait_for_selector(f"{root} .viewer-colours optgroup", state="attached", timeout=10000)
    colours, plates = _boxes(page, root)
    plates.select_option(label="Plate 3")
    colours.select_option(index=1)  # the template with one pick, orange

    # The blue has no pick there: the box starts from the file's color.
    picker = _picker(page, root)
    hex_code = picker.get_by_label("Hex code:")
    assert hex_code.input_value() == "#2040E0"
    hex_code.fill("#E01818")
    assert _mostly(_drawn_colours(page, root), "red")
    brightness = picker.get_by_label("Brightness:")
    brightness.fill("0")
    assert hex_code.input_value() == "#000000"
    brightness.fill("88")
    assert _mostly(_drawn_colours(page, root), "red")
    picker.get_by_role("button", name="Back to the file").click()
    assert _mostly(_drawn_colours(page, root), "blue") and hex_code.input_value() == "#2040E0"

    # What is typed and is no code changes nothing.
    hex_code.fill("#20")
    hex_code.blur()
    assert hex_code.input_value() == "#2040E0"

    picker.get_by_role("button", name="Save as template").click()
    picker.get_by_text("Saved as a template.").wait_for()
    conn = library_db.connect(tmp_path / "config")
    _template, picks = library_db.colour_templates(conn, model_id)[-1]
    conn.close()
    assert [(pick.filament_id, pick.colours) for pick in picks] == [(1, "FF7A1A:1"), (None, ""), (None, "2040E0:1")]
    page.close()


# --- translucent filament ---


def _middle(page, root) -> list[int]:
    """The color drawn in the middle of the view."""
    return page.evaluate("(sel) => document.querySelector(sel).viewer.sample(0.5, 0.45)", root)[:3]


def test_what_lies_behind_a_translucent_filament_shows_through(browser, layered_live_server, tmp_path):
    """The green part made translucent shows the red one let into its far
    corner; saved, the template draws it so again."""
    base, pack_id, model_id = layered_live_server
    page = browser.new_page(viewport={"width": 1280, "height": 800})
    problems = []
    page.on("pageerror", lambda error: problems.append(str(error)))
    login(page, base)
    root = _open_view(page, base, pack_id, model_id, "row")
    page.evaluate(
        """(sel) => {
          const { camera, controls } = document.querySelector(sel).viewer;
          controls.enableDamping = false;
          const away = camera.position.length();
          camera.position.set(1, 1, 1).setLength(away);
          controls.update();
        }""",
        root,
    )
    red, green, blue = _middle(page, root)
    assert green > 1.6 * red

    squares = page.locator(f"{root} .viewer-swatches .colour-swatch")
    assert squares.nth(1).get_attribute("title") == "#00B040"
    picker = _picker(page, root, 1)
    opacity = picker.get_by_label("Opacity:")
    assert opacity.input_value() == "100" and picker.locator("output").inner_text() == "100%"
    opacity.fill("25")
    red, green, blue = _middle(page, root)
    assert red > 1.6 * green, (red, green, blue)
    assert picker.locator("output").inner_text() == "25%"
    assert squares.nth(1).get_attribute("title") == "#00B040, 25% opacity"
    assert "is-translucent" in squares.nth(1).get_attribute("class")

    # Another color stays as opaque; the file's own goes back to solid.
    picker.get_by_label("Hex code:").fill("#2040E0")
    assert opacity.input_value() == "25" and _middle(page, root)[0] > 100
    picker.get_by_role("button", name="Back to the file").click()
    assert opacity.input_value() == "100" and _middle(page, root)[1] > 1.6 * _middle(page, root)[0]

    opacity.fill("40")
    picker.get_by_role("button", name="Save as template").click()
    picker.get_by_text("Saved as a template.").wait_for()
    conn = library_db.connect(tmp_path / "config")
    _template, picks = library_db.colour_templates(conn, model_id)[-1]
    conn.close()
    assert [(pick.filament_id, pick.colours) for pick in picks] == [(None, "E01818:1"), (None, "00B040:0.4")]
    assert opacity.input_value() == "40"
    # Gray is solid, and so is the file's own.
    colours, _plates = _boxes(page, root)
    colours.select_option(value="gray")
    red, green, blue = _middle(page, root)
    assert abs(red - green) < 12
    page.close()
    assert problems == []


def test_every_translucent_filament_is_drawn_and_not_hidden_by_another(browser, layered_live_server):
    """Both parts translucent: the inner one still shows through the outer,
    and what is behind them shows through both."""
    base, pack_id, model_id = layered_live_server
    page = browser.new_page(viewport={"width": 1280, "height": 800})
    login(page, base)
    root = _open_view(page, base, pack_id, model_id, "page")
    seen = page.evaluate(
        """(sel) => {
          const v = document.querySelector(sel).viewer;
          v.controls.enableDamping = false;
          const away = v.camera.position.length();
          v.camera.position.set(1, 1, 1).setLength(away);
          v.controls.update();
          const drawn = (red, green) => {
            v.showColours(new Map([
              [1, { code: '#E01818', opacity: red }], [2, { code: '#00B040', opacity: green }],
            ]));
            return v.sample(0.5, 0.45);
          };
          return [drawn(0.5, 0.5), drawn(0.1, 0.5), drawn(1, 1)];
        }""",
        root,
    )
    both, faint, solid = seen
    assert both[0] > faint[0] + 20, seen  # more red with more of the red part
    assert both[3] < 255 and faint[3] < both[3] and solid[3] == 255, seen
    page.close()


@pytest.mark.parametrize("where", ["row", "page"])
def test_a_step_file_is_drawn_in_its_own_colors(browser, cad_live_server, where):
    """They come with the mesh, so the Colors box appears with the model. A
    color can be tried, and there is no template to save it in."""
    base, pack_id, model_id = cad_live_server
    page = browser.new_page(viewport={"width": 1280, "height": 800})
    problems = []
    page.on("pageerror", lambda error: problems.append(str(error)))
    login(page, base)
    root = _open_view(page, base, pack_id, model_id, where)

    box = page.locator(f"{root} .viewer-colours select").first
    assert box.is_visible() and box.locator("option").all_inner_texts() == ["As designed", "Gray"]
    squares = page.locator(f"{root} .viewer-swatches .colour-swatch")
    assert squares.count() == 2
    drawn = _drawn_colours(page, root)
    assert drawn["red"] > 3 and drawn["blue"] > 3, drawn
    assert "precision" not in page.inner_text(f"{root} .viewer-stats")

    picker = _picker(page, root)
    assert picker.get_by_role("button", name="Save as template").is_hidden()
    assert picker.get_by_label("Template name:").is_hidden()
    before = picker.get_by_label("Hex code:").input_value()
    picker.get_by_label("Hex code:").fill("00b040")
    drawn = _drawn_colours(page, root)
    assert drawn["green"] > 3 and 0 in (drawn["red"], drawn["blue"]), drawn
    assert box.locator("option:checked").inner_text() == "Your colors"
    picker.get_by_role("button", name="Back to the file").click()
    assert picker.get_by_label("Hex code:").input_value() == before

    box.select_option(label="Gray")
    drawn = _drawn_colours(page, root)
    assert drawn["gray"] > 10 and drawn["red"] == drawn["blue"] == 0, drawn
    page.close()
    assert problems == []


def test_a_mesh_read_less_finely_says_so(browser, cad_live_server, monkeypatch):
    def coarse(self, path, ext, destination, **_how):
        solid = np.array([[(0, 0, 0), (1, 0, 0), (0, 1, 0)], [(0, 0, 0), (0, 1, 0), (0, 0, 1)]])
        destination.write_bytes(mesh_export.vectors_to_binary_stl(solid, coarse=True))
        return 2

    monkeypatch.setattr(mesh_export.MeshConverter, "convert", coarse)
    base, pack_id, model_id = cad_live_server
    page = browser.new_page(viewport={"width": 1280, "height": 800})
    login(page, base)
    root = _open_view(page, base, pack_id, model_id, "page")
    assert page.inner_text(f"{root} .viewer-stats") == (
        "2 triangles. Shown at a lower precision: the full precision needs too much memory or time."
    )
    assert not page.locator(f"{root} .viewer-colours").is_visible()
    page.close()
