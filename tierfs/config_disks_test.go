package tierfs

import (
	"reflect"
	"testing"
)

func TestStubRootsDiskWildcard(t *testing.T) {
	env := map[string]string{"TIERFS_MOUNT": "/m", "TIERFS_MANIFESTS": "/f", "TIERFS_REMOTE_BASE": "http://x"}
	conf := func(roots string) ([]string, error) {
		env["TIERFS_STUB_ROOTS"] = roots
		c, err := ConfigFromEnv(func(k string) string { return env[k] })
		return c.StubRoots, err
	}
	roots, err := conf("/extra/.stubs, /mnt/disk*/.stubs") // no such disk is mounted here: the rule stands all the same
	if err != nil {
		t.Fatal(err)
	}
	for path, want := range map[string]bool{
		"/mnt/disk1/.stubs/ab.mkv": true, "/mnt/disk10/.stubs/ab.mkv": true, "/extra/.stubs/ab.mkv": true,
		"/mnt/disks/.stubs/ab.mkv": false, "/mnt/disk/.stubs/ab.mkv": false, "/mnt/disk1x/.stubs/ab.mkv": false,
		"/mnt/disk1/x/.stubs/ab.mkv": false, "/mnt/disk1/.stubs/cd.mkv": false, "/extra/.stubs/ab.mkv1": false, "1/.stubs/ab.mkv": false,
	} {
		if got := stubAllowed(roots, &Manifest{ID: "ab", Ext: ".mkv", StubPath: path}); got != want {
			t.Errorf("%s: %v, want %v", path, got, want)
		}
	}
	for _, bad := range []string{"/mnt/*/.stubs", "/mnt/disk*x/.stubs", "/mnt/disk*/a*"} {
		if _, err = conf(bad); err == nil {
			t.Errorf("%s must be an error", bad)
		}
	}
	if roots, err = conf("/s1/.stubs,/s2/.stubs"); err != nil || !reflect.DeepEqual(roots, []string{"/s1/.stubs", "/s2/.stubs"}) {
		t.Fatalf("explicit list: %v %v", roots, err)
	}
}
