"""Install or update Kiln Spy's empirical profiles in the configured SQLite database."""
from config import DATABASE_PATH
from dashboard_service_profiles import install_empirical_profiles


def main() -> int:
    if not DATABASE_PATH.is_file():
        print(f"Database not found: {DATABASE_PATH}. Start Kiln Spy first.")
        return 1
    try:
        results = install_empirical_profiles()
    except ValueError as error:
        print(f"Profiles not installed: {error}")
        return 1
    for result in results:
        print(f'{result["action"]}: {result["name"]} (ID {result["id"]})')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
