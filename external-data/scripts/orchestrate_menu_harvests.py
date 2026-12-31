#!/usr/bin/env python3
"""Dispatch menu providers through one fleet, including opt-in development providers.

Uses the existing provider worker checkpoints, with separate shared supervisor
state. Dry-run is the default. Existing provider-specific CLIs remain supported.
"""
from __future__ import annotations

import argparse
from pathlib import Path

import orchestrate_doordash_harvests as doordash
import orchestrate_toast_harvests as toast
import orchestrate_grubhub_harvests as grubhub
import orchestrate_ubereats_harvests as ubereats
import orchestrate_clover_harvests as clover
import orchestrate_beyondmenu_harvests as beyondmenu
import orchestrate_skytab_harvests as skytab
import orchestrate_slice_harvests as slice_provider
import orchestrate_menufy_harvests as menufy
import orchestrate_square_harvests as square
import orchestrate_spoton_harvests as spoton
import orchestrate_cashapp_harvests as cashapp
import orchestrate_hungerrush_harvests as hungerrush
import orchestrate_appfront_harvests as appfront
import orchestrate_eatstreet_harvests as eatstreet
import orchestrate_allset_harvests as allset
import orchestrate_blizzfull_harvests as blizzfull
import orchestrate_ezordernow_harvests as ezordernow
import orchestrate_dinevate_harvests as dinevate
import orchestrate_kwickpos_harvests as kwickpos
import orchestrate_priority_commerce_harvests as priority_commerce
import orchestrate_paytronix_harvests as paytronix
import orchestrate_olo_harvests as olo
import orchestrate_activemenus_harvests as activemenus
import orchestrate_owner_harvests as owner
import orchestrate_chownow_harvests as chownow
import orchestrate_fromtherestaurant_harvests as fromtherestaurant
import orchestrate_mealkeyway_harvests as mealkeyway
import orchestrate_heartland_harvests as heartland
from menu_harvest_orchestrator_core import resume_provider, run_dispatch
import menu_challenge_watch as access

ROOT=Path(__file__).resolve().parents[2]


def parser():
    # Keep the established scheduling flags and their defaults consistent.
    p=doordash.parser()
    p.description=__doc__
    controls = p.add_mutually_exclusive_group()
    controls.add_argument('--resume-provider', choices=access.PROVIDERS,
                          help='Release one manual provider hold in this state and exit.')
    controls.add_argument('--challenge-report', action='store_true',
                          help='Summarize observed visits and challenges in this state and exit.')
    p.add_argument('--shallow', action='store_true',
                   help='capture pickup inventories without extra item requests, one branch per manifest row')
    p.add_argument('--lookahead', action='store_true',
                   help='Save dated pickup evidence during shallow DoorDash, Uber Eats, Toast and Grubhub visits')
    p.add_argument('--shallow-manifest', type=Path,
                   help='JSONL from plan_shallow_pilot.py. In shallow mode --clear-blocked-work '
                        'only releases the selected provider rows in this manifest.')
    p.add_argument('--restaurant-cooldown-jitter', type=float, nargs=2, metavar=('LOW', 'HIGH'),
                   help='Relative jitter for listing and profile reuse waits, e.g. -0.20 0.50. '
                        'Leaves the provider launch minimum unchanged.')
    p.set_defaults(state=ROOT/'external-data/raw-untracked/menu-orchestrator-state.local.json',
                   log_dir=ROOT/'external-data/raw-untracked/menu-orchestrator-logs',
                   output_dir=None,order_mode='both')
    p.add_argument('--providers',choices=('heartland','mealkeyway','fromtherestaurant','chownow','owner','activemenus','paytronix','priority-commerce','doordash','toast','grubhub','ubereats','clover','beyondmenu','skytab','slice','menufy','square','spoton','cashapp','hungerrush','appfront','eatstreet','allset','blizzfull','ezordernow','dinevate','kwickpos','olo'),nargs='+',default=['doordash','toast','grubhub','ubereats','clover','beyondmenu'],
                   help='providers to schedule (default: existing six; select development providers explicitly)')
    p.add_argument('--doordash-output-dir',type=Path,default=doordash.DEFAULT_OUTPUT_DIR)
    p.add_argument('--toast-output-dir',type=Path,default=toast.DEFAULT_OUTPUT_DIR)
    p.add_argument('--grubhub-output-dir',type=Path,default=grubhub.DEFAULT_OUTPUT_DIR)
    p.add_argument('--grubhub-sources-root',type=Path,default=grubhub.DEFAULT_SOURCES_ROOT)
    p.add_argument('--grubhub-max-option-items',type=int,default=0)
    p.add_argument('--ubereats-output-dir',type=Path,default=ubereats.DEFAULT_OUTPUT_DIR)
    p.add_argument('--ubereats-sources-root',type=Path,default=ubereats.DEFAULT_SOURCES_ROOT)
    p.add_argument('--ubereats-max-option-items',type=int,default=0)
    p.add_argument('--clover-output-dir',type=Path,default=clover.DEFAULT_OUTPUT_DIR)
    p.add_argument('--clover-order-mode',choices=('pickup','delivery','both'),default='pickup',help='Clover mode (default: pickup)')
    p.add_argument('--clover-delivery-address',help='optional Clover delivery address override; defaults to a nearby public address')
    p.add_argument('--clover-max-age-hours',type=float,default=clover.DEFAULT_MAX_AGE_HOURS,
                   help='maximum age of validated Clover catalog evidence (default: 24 hours)')
    p.add_argument('--beyondmenu-output-dir',type=Path,default=beyondmenu.DEFAULT_OUTPUT_DIR)
    p.add_argument('--beyondmenu-order-mode',choices=('pickup','delivery','both'),default='pickup')
    p.add_argument('--beyondmenu-discovery-state',type=Path,default=beyondmenu.DEFAULT_TARGETS,help='saved discovery JSONL for BeyondMenu targets')
    p.add_argument('--beyondmenu-cohort-only',action='store_const',const=None,dest='beyondmenu_discovery_state',help='use only BeyondMenu links in --restaurants')
    p.add_argument('--beyondmenu-max-age-hours',type=float,default=beyondmenu.DEFAULT_MAX_AGE_HOURS)
    p.add_argument('--beyondmenu-max-option-items',type=int,default=0)
    p.add_argument('--beyondmenu-options-delay',nargs=2,type=float,default=beyondmenu.OPTIONS_REQUEST_DELAY,metavar=('MIN','MAX'))
    p.add_argument('--beyondmenu-delivery-address')
    p.add_argument('--skytab-output-dir',type=Path,default=skytab.DEFAULT_OUTPUT_DIR)
    skytab.add_options(p,mixed=True)
    p.add_argument('--slice-output-dir',type=Path,default=slice_provider.DEFAULT_OUTPUT_DIR)
    slice_provider.add_options(p,mixed=True)
    p.add_argument('--menufy-output-dir',type=Path,default=menufy.DEFAULT_OUTPUT_DIR)
    menufy.add_options(p,mixed=True)
    p.add_argument('--square-output-dir',type=Path,default=square.DEFAULT_OUTPUT_DIR)
    square.add_options(p,mixed=True)
    p.add_argument('--spoton-output-dir',type=Path,default=spoton.DEFAULT_OUTPUT_DIR)
    spoton.add_options(p,mixed=True)
    p.add_argument('--cashapp-output-dir',type=Path,default=cashapp.DEFAULT_OUTPUT_DIR)
    cashapp.add_options(p,mixed=True)
    p.add_argument('--hungerrush-output-dir',type=Path,default=hungerrush.DEFAULT_OUTPUT_DIR)
    hungerrush.add_options(p,mixed=True)
    p.add_argument('--appfront-output-dir',type=Path,default=appfront.DEFAULT_OUTPUT_DIR)
    appfront.add_options(p,mixed=True)
    p.add_argument('--eatstreet-output-dir',type=Path,default=eatstreet.DEFAULT_OUTPUT_DIR)
    eatstreet.add_options(p,mixed=True)
    p.add_argument('--allset-output-dir',type=Path,default=allset.DEFAULT_OUTPUT_DIR)
    allset.add_options(p,mixed=True)
    p.add_argument('--blizzfull-output-dir',type=Path,default=blizzfull.DEFAULT_OUTPUT_DIR)
    blizzfull.add_options(p,mixed=True)
    p.add_argument('--ezordernow-output-dir',type=Path,default=ezordernow.DEFAULT_OUTPUT_DIR)
    ezordernow.add_options(p,mixed=True)
    p.add_argument('--dinevate-output-dir',type=Path,default=dinevate.DEFAULT_OUTPUT_DIR)
    dinevate.add_options(p,mixed=True)
    p.add_argument('--kwickpos-output-dir',type=Path,default=kwickpos.DEFAULT_OUTPUT_DIR)
    kwickpos.add_options(p,mixed=True)
    p.add_argument('--priority-commerce-output-dir',type=Path,default=priority_commerce.DEFAULT_OUTPUT_DIR)
    priority_commerce.add_options(p,mixed=True)
    p.add_argument('--paytronix-output-dir',type=Path,default=paytronix.DEFAULT_OUTPUT_DIR)
    paytronix.add_options(p,mixed=True)
    p.add_argument('--olo-output-dir',type=Path,default=olo.DEFAULT_OUTPUT_DIR)
    olo.add_options(p,mixed=True)
    p.add_argument('--activemenus-output-dir',type=Path,default=activemenus.DEFAULT_OUTPUT_DIR)
    activemenus.add_options(p,mixed=True)
    p.add_argument('--owner-output-dir',type=Path,default=owner.DEFAULT_OUTPUT_DIR)
    owner.add_options(p,mixed=True)
    p.add_argument('--chownow-output-dir',type=Path,default=chownow.DEFAULT_OUTPUT_DIR)
    chownow.add_options(p)
    p.add_argument('--fromtherestaurant-output-dir',type=Path,default=fromtherestaurant.DEFAULT_OUTPUT_DIR)
    fromtherestaurant.add_options(p)
    p.add_argument('--mealkeyway-output-dir',type=Path,default=mealkeyway.DEFAULT_OUTPUT_DIR)
    mealkeyway.add_options(p)
    p.add_argument('--heartland-output-dir',type=Path,default=heartland.DEFAULT_OUTPUT_DIR)
    heartland.add_options(p)
    for action in p._actions:
        if action.dest=='output_dir':
            action.help='optional common output root; uses one subdirectory per provider'
        if action.dest=='order_mode':
            action.help='DoorDash, Grubhub and Uber Eats mode (default: both); Toast uses takeout; Clover/BeyondMenu have their own mode flags; development providers use pickup'
    return p


def scheduler(args):
    if getattr(args, 'resume_provider', None) or getattr(args, 'challenge_report', False):
        if args.run or args.clear_blocked_work or args.unpause_profile:
            raise ValueError('Use a separate command for challenge controls')
        path = args.state
        if getattr(args, "shallow", False):
            if not args.output_dir:
                raise ValueError('Specify the shallow run with --output-dir')
            path = args.output_dir / 'shallow' / 'state.json'
        if args.resume_provider:
            return resume_provider(path, args.resume_provider)
        return access.report(path)
    if getattr(args, 'shallow', False):
        from shallow_harvest import dispatch
        return dispatch(args)
    if getattr(args, 'lookahead', False):
        raise ValueError('--lookahead requires --shallow')
    if getattr(args, 'shallow_manifest', None):
        raise ValueError('--shallow-manifest requires --shallow')
    providers=[]
    for name in dict.fromkeys(args.providers):
        provider_args=argparse.Namespace(**vars(args))
        provider_args.output_dir=(args.output_dir/name if args.output_dir else getattr(args,name.replace('-','_')+'_output_dir'))
        module={'heartland':heartland,'mealkeyway':mealkeyway,'fromtherestaurant':fromtherestaurant,'chownow':chownow,'owner':owner,'activemenus':activemenus,'paytronix':paytronix,'priority-commerce':priority_commerce,'doordash':doordash,'toast':toast,'grubhub':grubhub,'ubereats':ubereats,'clover':clover,'beyondmenu':beyondmenu,'skytab':skytab,'slice':slice_provider,'menufy':menufy,'square':square,'spoton':spoton,'cashapp':cashapp,'hungerrush':hungerrush,'appfront':appfront,'eatstreet':eatstreet,'allset':allset,'blizzfull':blizzfull,'ezordernow':ezordernow,'dinevate':dinevate,'kwickpos':kwickpos,'olo':olo}[name]
        providers.append(module.provider_adapter(provider_args))
    if args.grubhub_max_option_items<0:raise ValueError('--grubhub-max-option-items cannot be negative')
    if args.ubereats_max_option_items<0:raise ValueError('--ubereats-max-option-items cannot be negative')
    if any(p in args.providers for p in ('toast','grubhub','ubereats')) and args.pacing=='human-breaks':
        raise ValueError('Toast, Grubhub and Uber Eats support --pacing human or fast; use human for mixed runs')
    return run_dispatch(args,providers,namespaced=True)


def main():
    args=parser().parse_args()
    if args._worker:
        raise SystemExit('Use the provider-specific worker entry points')
    return scheduler(args)


if __name__=='__main__':
    raise SystemExit(main())
