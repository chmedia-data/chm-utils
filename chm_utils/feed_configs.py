"""Resolve a feed config into the concrete config for one portal:variant.

Pure functions, standard library only — no IO, no clients. Shared so that the
consumers which validate these configs and the ones which apply them resolve
them identically.

A config declares its variations at the root and its parameters below.
`get_portal_variant_configs` applies two layers:

1. **Variables** — `$portals` / `$variants` dicts collapse to the value matching
   the portal or variant, with fnmatch patterns and a `default` key.
2. **Overrides** — dot-path assignments declared by a variation, applied on top.

    from chm_utils.feed_configs import get_portal_variant_configs

    configs = get_portal_variant_configs(feed_config, portals=['p1'])
    # {'p1:variant_a': {...}, 'p1:default': {...}}

Overrides are read from two places. A variation randomising across several
variants declares them per entry of `variants`; a variation assigning a single
variant declares them on itself, keyed by its `variant_id`. Variation-level
overrides run first, so the variant level wins where both target a path.
"""

import fnmatch
import json
import re

VARIABLE_KEYS = ["$variants", "$portals"]


def find_resolve_key(obj, variable_key, portal, variant_id):
    """Return the key of a `$variants`/`$portals` dict to resolve against.

    Resolution order: exact match, then the *longest* matching fnmatch pattern
    (longest wins because it is the most specific — `a_p1_*` beats `a_*`), then
    `default`.

    Raises:
        Exception: no exact match, no matching pattern and no `default` key.
    """
    resolve_key = portal if '$portals' in variable_key else variant_id

    if resolve_key in obj[variable_key]:
        return resolve_key

    matching_keys = [i for i in obj[variable_key].keys() if fnmatch.fnmatch(resolve_key, i)]
    if len(matching_keys) > 0:
        return sorted(matching_keys, key=len, reverse=True)[0]
    elif 'default' in obj[variable_key]:
        return 'default'
    else:
        raise Exception(f"Config variable could not be resolved! Resolve key '{resolve_key}' could not be found in '{','.join(obj[variable_key].keys())}'.")


def replace_variable(obj, variable_key, portal, variant_id):
    """Replace a variable section with its resolved value.

    When the resolved value is a dict it is merged with its parent's remaining
    keys, so siblings of the `$variants` key survive resolution.
    """
    resolve_key = find_resolve_key(obj, variable_key, portal, variant_id)

    new_obj = obj[variable_key][resolve_key]

    if isinstance(new_obj, dict):
        for k, v in obj.items():
            if k != variable_key:
                new_obj[k] = v

    return new_obj


def resolve_variables(obj, portal, variant_id="default", root=None):
    """Recursively collapse every `$variants`/`$portals` section in a config.

    Returns a new object; the input is not mutated.

        {"section": {"$variants": {"a_*": 1, "default": 2}}}
        -> {"section": 1}    # variant_id='a_p1'
    """
    obj = json.loads(json.dumps(obj))

    root = root or obj

    if isinstance(obj, dict):
        matching_variable_key = [i for i in VARIABLE_KEYS if i in obj]

        if len(matching_variable_key) > 0:
            variable_key = matching_variable_key[0]
            return replace_variable(obj, variable_key, portal, variant_id)
        else:
            for k, v in obj.items():
                obj[k] = resolve_variables(v, portal, variant_id, root)
            return obj
    elif isinstance(obj, list):
        return [resolve_variables(i, portal, variant_id, root) for i in obj]
    else:
        return obj


# The cohort hierarchy, each label mapped to its parent. It mirrors the
# `parent` of every entry in chm-configs `configs/org/cohorts.yml`, and the
# chm-configs tests fail when the two disagree. Each level splits its parent
# completely and without overlap, so the leaves partition every request:
#
#   all                 every request
#     loggedin          logged in and has a user id
#       subs            logged in (with user id), subscriber
#       nonsubs         logged in (with user id), no subscription
#     anonymous         everyone else
#
# The table lives here and is not read from the registry because these are
# pure functions without IO, and a new label needs a code change anyway: the
# api has to learn its predicate (`api/src/cohorts.go` in chm-recommendations)
# before any config may name it.
COHORT_PARENTS = {
    'all': None,
    'loggedin': 'all',
    'anonymous': 'all',
    'subs': 'loggedin',
    'nonsubs': 'loggedin',
}

# Variations from before cohort labels gated on raw `conditions`. The two
# expressions ever used map onto the cohort they became; any other expression
# keeps a pool of its own.
LEGACY_CONDITION_COHORTS = {
    '': 'all',
    'User.IsSubscriber': 'subs',
}


def cohort_leaves(cohort):
    """The leaf cohorts that make up `cohort`, itself if it has no children.

        cohort_leaves('loggedin') -> {'subs', 'nonsubs'}
        cohort_leaves('all')      -> {'subs', 'nonsubs', 'anonymous'}

    Raises:
        ValueError: `cohort` is not in COHORT_PARENTS.
    """
    if cohort not in COHORT_PARENTS:
        raise ValueError(
            f"Unknown cohort '{cohort}'. Register it in chm-configs "
            f"configs/org/cohorts.yml and in chm_utils.feed_configs.COHORT_PARENTS."
        )
    children = [c for c, parent in COHORT_PARENTS.items() if parent == cohort]
    if not children:
        return {cohort}
    return set().union(*(cohort_leaves(c) for c in children))


def variation_pools(variation):
    """The allocation pools a variation draws its `percent` from.

    A pool is one leaf cohort (`subs`, `nonsubs`, `anonymous`), counted per
    portal. A variation draws on every leaf its cohort is made of: a `loggedin`
    experiment draws on `subs` and `nonsubs`, a `subs` variation on `subs`
    alone, a default (`all`) on all three. A variation without a `cohort`
    label falls back to its legacy `conditions`.

    Raises:
        ValueError: the variation names a cohort that is not in COHORT_PARENTS.
            The api refuses such a variation too, so it is a config error and
            not an audience to guess.
    """
    if 'cohort' in variation:
        return frozenset(cohort_leaves(variation['cohort']))
    conditions = '|'.join(sorted(variation.get('conditions', [])))
    if conditions in LEGACY_CONDITION_COHORTS:
        return frozenset(cohort_leaves(LEGACY_CONDITION_COHORTS[conditions]))
    return frozenset([f'conditions:{conditions}'])


def get_portal_variant_ids(config, portals):
    """List the `portal:variant_id` combinations a config resolves to.

    These are the feed objects scoring computes, so a variant left out here is
    served as an empty feed to every request the api assigns to it, and a
    variant listed needlessly only costs compute.

    Every variation draws on the pools of its cohort (see `variation_pools`).
    The api assigns a request the first variation it matches, so variations
    are walked in config order, per portal: an experiment variant adds its
    `percent` to each of its pools, any other type fills them (it assigns its
    single variant to everyone left in its cohort), and a variation is computed
    while at least one of its pools has share left. A `subs` variation
    therefore does not take the share of a later `loggedin` experiment, which
    still serves `nonsubs`, and a default is kept while any leaf is left over,
    `anonymous` after a full `loggedin` experiment for instance (DATA-3462).
    A full `loggedin` experiment listed before a `subs` variation fills `subs`
    and drops it, as the api would never reach it; chm-configs requires the
    narrower cohort first. Variations naming `portals` only apply to those
    portals; a portal left without any variant falls back to `default`.

    Supports both the current schema (`type`, plus `variants` for experiments)
    and the legacy one (`variation_type` with a `variant_id` per object).
    """
    portal_variants = []

    default_variations = [{
        'variation_type': 'default',
        'variant_id': 'default'
    }]
    variations = config.get('variations', default_variations)

    flattened_variations = []
    for v in variations:
        if 'variants' in v:
            for variant_config in v['variants']:
                flattened_var = {
                    'variation_type': v['type'],
                    'variant_id': variant_config['id'],
                    'percent': variant_config['percent'],
                    'pools': variation_pools(v)
                }
                if 'portals' in v:
                    flattened_var['portals'] = v['portals']
                flattened_variations.append(flattened_var)
        else:
            flattened_var = {
                'variation_type': v.get('type', v.get('variation_type')),
                'variant_id': v['variant_id'],
                'pools': variation_pools(v)
            }
            if 'percent' in v:
                flattened_var['percent'] = v['percent']
            if 'portals' in v:
                flattened_var['portals'] = v['portals']
            flattened_variations.append(flattened_var)

    variations = flattened_variations

    pools = set().union(*(i['pools'] for i in variations))

    for portal in portals:
        pool_percs = {i: 0 for i in pools}
        portal_has_variant = False
        for variation in variations:
            is_portal_in_variation = not "portals" in variation or portal in variation.get('portals', [])
            has_share_left = any(pool_percs[p] < 100 for p in variation['pools'])
            is_required = is_portal_in_variation and has_share_left
            if is_required:
                portal_variants.append(f'{portal}:{variation["variant_id"]}')
                portal_has_variant = True
                for p in variation['pools']:
                    if variation["variation_type"] == "experiment":
                        pool_percs[p] += variation['percent']
                    else:
                        pool_percs[p] = 100

        if not portal_has_variant:
            portal_variants.append(f'{portal}:default')

    return list(set(portal_variants))


def parse_path(path):
    """Parse a dot-separated override path with bracket notation into parts.

        'subfeeds.subfeed.filtering[0].params.criteria'
        -> ['subfeeds', 'subfeed', 'filtering', 0, 'params', 'criteria']
    """
    parts = []
    for part in path.split('.'):
        match = re.match(r'^(\w+)\[(\d+)\]$', part)
        if match:
            parts.append(match.group(1))
            parts.append(int(match.group(2)))
        else:
            parts.append(part)
    return parts


def resolve_overrides(obj, variant_id="default"):
    """Apply the overrides declared for `variant_id` on top of a config.

    Reads overrides from both places a variation can declare them: on the
    variation itself (matched by its `variant_id`, for a variation assigning a
    single variant) and on each entry of `variants` (matched by `id`, for one
    randomising across several). Variation-level overrides are applied first,
    so variant-level ones win where both target a path.

    A dict value is merged into a dict target, so an override can add keys to a
    `params` block without restating it; anything else replaces the target.
    Returns a new object; the input is not mutated.
    """
    obj = json.loads(json.dumps(obj))

    def apply(overrides):
        for override in overrides:
            parts = parse_path(override['path'])
            target = obj
            for part in parts[:-1]:
                target = target[part]
            if isinstance(override['value'], dict) and isinstance(target.get(parts[-1]), dict):
                target[parts[-1]] = {**target[parts[-1]], **override['value']}
            else:
                target[parts[-1]] = override['value']

    for variation in obj.get('variations', []):
        if variation.get('variant_id') == variant_id:
            apply(variation.get('overrides', []))
        for variant in variation.get('variants', []):
            if variant.get('id') == variant_id:
                apply(variant.get('overrides', []))

    return obj


def get_portal_variant_configs(config, portals):
    """Resolve a feed config into one fully resolved config per portal:variant.

        {'p1:variant_a': {...}, 'p1:default': {...}}

    Variables are resolved before overrides, so an override path targets the
    config as it looks after `$portals`/`$variants` have collapsed.
    """
    response = {}
    portal_variants = get_portal_variant_ids(config, portals)
    for i in portal_variants:
        portal, variant_id = i.split(':')
        resolved = resolve_variables(config, portal, variant_id)
        response[i] = resolve_overrides(resolved, variant_id)
    return response
