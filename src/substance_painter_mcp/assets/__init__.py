"""Find, download and stage materials for Painter, with or without Painter running.

Sources:

* ``local``     what is already on this machine: Painter's own library folders (including
                Substance 3D Assets downloaded in Painter or from the website), extra folders
                in ``SP_MCP_LIBRARY_DIRS``, ``.sbsar`` files in Downloads, and this server's
                download cache. With Painter running its shelf is searched as well.
* ``polyhaven`` Poly Haven's public API (CC0 textures and HDRIs; free for any use).
* ``ambientcg`` ambientCG's public API (CC0 materials, ``.sbsar`` substances, decals, HDRIs).
* ``adobe``     Adobe Substance 3D Assets has no public API, and Adobe's terms forbid reaching
                its services through anything but the interfaces Adobe provides. Searches
                therefore return a link to Adobe's own catalogue search; downloads happen in
                Painter's Assets window or on the website (unmetered for Collection and
                Texturing subscribers), after which the ``local`` source finds the file.

Nothing here spends money: none of the sources sell anything through an API.
"""
