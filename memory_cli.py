"""显式管理已授权的常用地点；本系统绝不自动保存用户位置。"""
import argparse
from memory_service import MemoryService
from schema import PlaceCandidate


def main():
    parser = argparse.ArgumentParser(description="常用地点记忆管理")
    parser.add_argument("--db", default="./saved_places.sqlite3")
    parser.add_argument("--user-id", default="local_user")
    sub = parser.add_subparsers(dest="command", required=True)
    add = sub.add_parser("add", help="手动添加常用地点（交互 Agent 会自动记忆已确定地点）")
    add.add_argument("--alias", required=True)
    add.add_argument("--name", required=True)
    add.add_argument("--address", default="")
    add.add_argument("--poi-id", default=None)
    add.add_argument("--kind", default="other", choices=["home", "hospital", "relative", "work", "other"])
    sub.add_parser("list")
    delete = sub.add_parser("delete")
    delete.add_argument("--alias", required=True)
    args = parser.parse_args()
    mem = MemoryService(args.db)
    if args.command == "add":
        print("请确认用户已授权保存该地点。输入 YES 才保存：")
        if input().strip() != "YES":
            print("已取消保存")
            return
        mem.save_place(args.user_id, args.alias, PlaceCandidate(
            name=args.name, address=args.address, poi_id=args.poi_id,
        ), kind=args.kind, user_consented=True)
        print("已保存")
    elif args.command == "list":
        for item in mem.list_places(args.user_id, include_invalid=True):
            status = "，地址待更新" if not item["is_valid"] else ""
            print(f"{item['alias']} -> {item['name']}  {item['address']}  ({item['kind']}{status})")
    else:
        print("已删除记录数：", mem.delete_place(args.user_id, args.alias))


if __name__ == "__main__":
    main()
