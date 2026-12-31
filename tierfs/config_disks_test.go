package tierfs

import (
	"os"
	"path/filepath"
	"reflect"
	"testing"
)

func TestStubRootsDiskWildcard(t *testing.T) {
	mnt := t.TempDir()
	for _, n := range []string{"disk2", "disk10", "disk1", "disk3", "disks", "diskx"} {
		if err := os.Mkdir(filepath.Join(mnt, n), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	old := isMount
	isMount = func(d string) bool { return filepath.Base(d) != "disk3" } // disk3: empty mount point
	defer func() { isMount = old }()
	env := map[string]string{"TIERFS_MOUNT": "/m", "TIERFS_MANIFESTS": "/f", "TIERFS_REMOTE_BASE": "http://x",
		"TIERFS_STUB_ROOTS": "/extra/.stubs, " + mnt + "/disk*/.stubs"}
	get := func(k string) string { return env[k] }
	c, err := ConfigFromEnv(get)
	want := []string{"/extra/.stubs"}
	for _, n := range []string{"disk1", "disk2", "disk10"} {
		want = append(want, mnt+"/"+n+"/.stubs")
	}
	if err != nil || !reflect.DeepEqual(c.StubRoots, want) {
		t.Fatalf("got %v, %v; want %v", c.StubRoots, err, want)
	}
	env["TIERFS_STUB_ROOTS"] = mnt + "/nowhere/disk*/.stubs" // matches nothing: a start error
	if _, err = ConfigFromEnv(get); err == nil {
		t.Fatal("a rule that matches no disk must be an error")
	}
	env["TIERFS_STUB_ROOTS"] = "/s1/.stubs,/s2/.stubs" // explicit list as before
	if c, err = ConfigFromEnv(get); err != nil || !reflect.DeepEqual(c.StubRoots, []string{"/s1/.stubs", "/s2/.stubs"}) {
		t.Fatalf("explicit list: %v %v", c.StubRoots, err)
	}
}
