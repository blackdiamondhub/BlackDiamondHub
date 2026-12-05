"""List the cameras on each configured UniFi Protect site (manual check).

    python test_api.py

Not a test: everything runs under __main__, so test discovery can import this
file without loading settings or reaching a camera or the database.
"""


def main():
    import os

    import django

    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'BlackDiamondHub.settings')
    django.setup()

    from cameras.protect_api import get_protect_cameras

    sites = get_protect_cameras()
    if sites:
        for site in sites:
            print(f"\n{site['name']} ({site['host']}):")
            for c in site['cameras']:
                print(f"  - {c['name']} ({c['stream_name']})")
                print(f"    RTSP: {c['rtsp_url']}")
                if c.get('is_ptz'):
                    print(f"    PTZ: {c['ptz_presets']} presets")
    else:
        print("No sites configured")


if __name__ == '__main__':
    main()