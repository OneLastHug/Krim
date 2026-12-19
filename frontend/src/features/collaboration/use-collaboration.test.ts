import { beforeEach, expect, test } from "vitest";
import { markRoomRead } from "./use-collaboration";

beforeEach(() => {
  localStorage.clear();
});

test("markRoomRead advances a room cursor monotonically", () => {
  markRoomRead("workspace-1", "room-1", 10);
  markRoomRead("workspace-1", "room-1", 4);
  expect(localStorage.getItem("krim:collab:read-seq:workspace-1:room-1")).toBe("10");
});
