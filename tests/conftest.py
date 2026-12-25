from helpers import load_fb_script

for _script_name in (
    "fb2_utils",
    "extract_text",
    "validate_fb2",
    "cleanup_fb2",
    "reformat_fb2",
    "compare_text",
):
    load_fb_script(_script_name)
