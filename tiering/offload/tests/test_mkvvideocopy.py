"""A copied video (the donor carries the original's own picture) never reaches the encode branch that fills plan's
rate lists; plan returns them all the same (mkv-audio lab: UnboundLocalError on `tight` in every video-copy rebuild)."""
import ast
import inspect

from tiering.offload import stitch as st


def test_plan_binds_tight_before_the_video_copy_or_encode_branch():
    fn = next(n for n in ast.parse(inspect.getsource(st)).body if isinstance(n, ast.FunctionDef) and n.name == "_plan")
    top = [t.id for n in fn.body if isinstance(n, ast.Assign) for tg in n.targets
           for t in (tg.elts if isinstance(tg, ast.Tuple) else [tg]) if isinstance(t, ast.Name)]
    assert "tight" in top
