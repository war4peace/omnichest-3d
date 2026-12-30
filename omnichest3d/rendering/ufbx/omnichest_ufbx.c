// OmniChest 3D's wrapper over ufbx (ufbx.c/ufbx.h beside it, v0.23.1, MIT): one
// FBX file in, its triangles out, in world space and in the axes the file holds
// them in - what assimp's Triangulate and PreTransformVertices gave
// rendering/assimp_thumbnail.py, so a model is drawn as it is stored.
//
// Built by scripts/build-readers.sh into libomnichest_ufbx.so beside it and loaded
// with ctypes by rendering/fbx_mesh.py.
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "ufbx.h"

typedef struct omnichest_mesh {
    float *xyz;         // triangles * 9 floats, three corners a triangle
    size_t triangles;
    unsigned version;   // the file's FBX version, 6100 for FBX 6.1
    char error[1024];   // why it could not be read, when omnichest_load says so
} omnichest_mesh;

unsigned omnichest_ufbx_version(void) { return UFBX_HEADER_VERSION; }

// 0 with out->xyz filled (free it with omnichest_free), -1 with out->error.
int omnichest_load(const char *path, omnichest_mesh *out) {
    memset(out, 0, sizeof(*out));
    ufbx_load_opts opts;
    memset(&opts, 0, sizeof(opts));
    ufbx_error error;
    ufbx_scene *scene = ufbx_load_file(path, &opts, &error);
    if (!scene) {
        // Its own words, and what it adds about where: "Failed to load" alone
        // says nothing a reader can use.
        if (error.info_length > 0)
            snprintf(out->error, sizeof(out->error), "%s: %s", error.description.data, error.info);
        else
            snprintf(out->error, sizeof(out->error), "%s", error.description.data);
        return -1;
    }
    out->version = scene->metadata.version;
    size_t total = 0, max_face = 0;
    for (size_t i = 0; i < scene->nodes.count; i++) {
        ufbx_mesh *mesh = scene->nodes.data[i]->mesh;
        if (!mesh) continue;
        total += mesh->num_triangles;
        if (mesh->max_face_triangles > max_face) max_face = mesh->max_face_triangles;
    }
    out->xyz = (float *)malloc((total ? total : 1) * 9 * sizeof(float));
    uint32_t *idx = (uint32_t *)malloc((max_face ? max_face : 1) * 3 * sizeof(uint32_t));
    if (!out->xyz || !idx) {
        free(out->xyz);
        free(idx);
        out->xyz = NULL;
        strcpy(out->error, "not enough memory for its triangles");
        ufbx_free_scene(scene);
        return -1;
    }
    // Every node that holds a mesh, so a mesh used twice is drawn twice,
    // each where its node puts it.
    size_t o = 0;
    for (size_t i = 0; i < scene->nodes.count; i++) {
        ufbx_node *node = scene->nodes.data[i];
        ufbx_mesh *mesh = node->mesh;
        if (!mesh) continue;
        for (size_t f = 0; f < mesh->faces.count; f++) {
            // 0 for a point or a line, which have no surface to draw.
            uint32_t n = ufbx_triangulate_face(idx, max_face * 3, mesh, mesh->faces.data[f]);
            for (uint32_t k = 0; k < n * 3; k++) {
                ufbx_vec3 p = ufbx_get_vertex_vec3(&mesh->vertex_position, idx[k]);
                p = ufbx_transform_position(&node->geometry_to_world, p);
                out->xyz[o++] = (float)p.x;
                out->xyz[o++] = (float)p.y;
                out->xyz[o++] = (float)p.z;
            }
        }
    }
    out->triangles = o / 9;
    free(idx);
    ufbx_free_scene(scene);
    return 0;
}

void omnichest_free(omnichest_mesh *m) {
    free(m->xyz);
    m->xyz = NULL;
}
