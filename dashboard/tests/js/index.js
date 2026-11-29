// Entry point so `node --test tests/js/` works on Node 22+, where --test takes
// files or globs rather than directories. Node 20 scans the directory itself
// and runs the *.test.mjs files directly.
import('./qw_components.test.mjs');
import('./safe_html.test.mjs');
import('./coverage_render.test.mjs');
