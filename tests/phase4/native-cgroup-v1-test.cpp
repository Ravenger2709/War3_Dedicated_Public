// Compile against the patched upstream checkout with -ffunction-sections
// -fdata-sections -Wl,--gc-sections and the normal GHost include paths.
// Run with a fresh temporary directory as the only argument.
#include "map.cpp"

#include <cassert>

static void TestMembership()
{
    NativeCgroupV1Membership first={}, second={};
    assert(NativeCgroupV1ParseMembership(
        "9:blkio:/docker/container\n8:memory:/docker/container\n1:name=systemd:/\n",first));
    assert(first.hierarchy==8 && first.controllers=="memory" && first.path=="/docker/container");
    assert(NativeCgroupV1ParseMembership("8:memory:/docker/container\n0::/\n",second));
    assert(first==second);
    assert(NativeCgroupV1ParseMembership("7:memory:/docker/container\n",second));
    assert(!(first==second));
    assert(NativeCgroupV1ParseMembership("8:memory:/docker/other\n",second));
    assert(!(first==second));
    assert(NativeCgroupV1ParseMembership("8:cpu,memory:/docker/container\n",second));
    assert(!(first==second));

    for(const char *bad : {"", "0::/\n", "8:kmemory:/docker/container\n",
                           "0:memory:/docker/container\n", "8:memory:/\n",
                           "8:memory:/docker/container", "8:memory:/docker/container/\n",
                           "8:memory:/docker//container\n", "8:memory:/docker/./container\n",
                           "8:memory:/docker/../container\n", "8:memory:/docker/container\r\n",
                           "8:memory:docker/container\n", "-8:memory:/docker/container\n",
                           "18446744073709551616:memory:/docker/container\n",
                           "8:memory:/docker/container\n8:cpu:/\n",
                           "8:memory:/docker/container\n9:memory:/docker/container\n",
                           "8:memory,cpu,memory:/docker/container\n",
                           "8:memory,:/docker/container\n", "8:,memory:/docker/container\n",
                           "8:memory:/docker/container\ninvalid\n"})
        assert(!NativeCgroupV1ParseMembership(bad,second));
    string nul="8:memory:/docker/valid";
    nul.append(1,'\0').append("hidden\n");
    assert(!NativeCgroupV1ParseMembership(nul,second));
}

static void TestMount()
{
    const string good="34 33 0:24 / /sys/fs/cgroup/memory ro,nosuid shared:5 - cgroup cgroup rw,memory\n";
    assert(NativeCgroupV1FullMount("33 20 0:23 / /sys/fs/cgroup ro - tmpfs tmpfs ro\n"+good,34));
    assert(!NativeCgroupV1FullMount(good,33));
    assert(!NativeCgroupV1FullMount(good+good,34));
    for(const char *bad : {
        "34 33 0:24 /docker /sys/fs/cgroup/memory ro - cgroup cgroup rw,memory\n",
        "34 33 0:24 / /sys/fs/cgroup/memory2 ro - cgroup cgroup rw,memory\n",
        "34 33 0:24 / /sys/fs/cgroup/memory ro - cgroup2 cgroup rw,memory\n",
        "34 33 0:24 / /sys/fs/cgroup/memory ro - cgroup cgroup rw,name=memory\n",
        "34 33 0:24 / /sys/fs/cgroup/memory ro - cgroup cgroup rw,kmemory\n",
        "34 33 0:24 / /sys/fs/cgroup/memory ro - cgroup cgroup rw,memory"})
        assert(!NativeCgroupV1FullMount(bad,34));
}

static void Write( const string &dir, const char *name, const string &value )
{
    ofstream file((dir+"/"+name).c_str());
    file << value;
    file.close();
    assert(file);
}

static void TestWalk( const string &rootPath )
{
    const string parent=rootPath+"/docker", leaf=parent+"/container";
    assert(mkdir(parent.c_str(),0700)==0 && mkdir(leaf.c_str(),0700)==0);
    for(const string &dir : {rootPath,parent,leaf})
    {
        Write(dir,"memory.use_hierarchy","1\n");
        Write(dir,"memory.limit_in_bytes","9223372036854771712\n");
        Write(dir,"memory.usage_in_bytes","0\n");
    }
    const string members=std::to_string(getpid())+"\n";
    Write(leaf,"cgroup.procs",members);
    NativeCgroupFD root(open(rootPath.c_str(),O_RDONLY|O_DIRECTORY|O_CLOEXEC|O_NOFOLLOW));
    NativeCgroupFD fdinfo(open("/proc/self/fdinfo",O_RDONLY|O_DIRECTORY|O_CLOEXEC));
    uint64_t mountID=0;
    assert(NativeCgroupMountID(fdinfo.Get(),root.Get(),mountID));
    auto check=[&](bool valid, uint64_t bytes)
    {
        uint64_t headroom=99;
        assert(NativeCgroupV1Walk(fdinfo.Get(),mountID,root.Get(),"/docker/container",headroom)==valid);
        assert(headroom==bytes);
    };

    check(false,0); // All levels are unlimited.
    Write(rootPath,"memory.limit_in_bytes","268435456\n");
    check(false,0); // The hierarchy root cannot supply an enforced limit.
    Write(rootPath,"memory.limit_in_bytes","9223372036854771712\n");
    Write(parent,"memory.limit_in_bytes","268435456\n");
    Write(parent,"memory.usage_in_bytes","260046848\n");
    Write(parent,"memory.stat","inactive_file 201326592\nfile 218103808\ncache 218103808\n");
    check(true,8388608); // A finite ancestor suffices; v1 receives zero cache credit.
    Write(leaf,"memory.limit_in_bytes","536870912\n");
    Write(leaf,"memory.usage_in_bytes","10485760\n");
    check(true,8388608);
    Write(parent,"memory.limit_in_bytes","9223372036854771712\n");
    check(true,526385152);
    Write(leaf,"memory.usage_in_bytes","536870912\n");
    check(true,0);
    Write(leaf,"memory.usage_in_bytes","536870913\n");
    check(false,0);
    Write(leaf,"memory.usage_in_bytes","10485760\n");

    for(const string &dir : {rootPath,parent,leaf})
    {
        Write(dir,"memory.use_hierarchy","0\n");
        check(false,0);
        Write(dir,"memory.use_hierarchy","1\n");
    }
    for(const char *bad : {"max\n","0\n","-1\n","9223372036854771713\n","18446744073709551616\n",
                           "268435456","268435456\n1\n","268435456 \n"})
    {
        Write(parent,"memory.limit_in_bytes",bad);
        check(false,0);
    }
    Write(parent,"memory.limit_in_bytes","9223372036854771712\n");
    Write(parent,"memory.usage_in_bytes","junk\n");
    check(false,0); // Unlimited ancestors still require valid counters.
    Write(parent,"memory.usage_in_bytes","260046848\n");
    Write(leaf,"cgroup.procs",members+"truncated");
    check(false,0);
    Write(leaf,"cgroup.procs",std::to_string((uint64_t)getpid()+1)+"\n");
    Write(parent,"cgroup.procs",members);
    check(false,0); // Parent membership cannot substitute for leaf membership.
    Write(leaf,"cgroup.procs",members);

    assert(symlink(leaf.c_str(),(parent+"/linked").c_str())==0);
    for(const char *bad : {"/docker/linked","/docker/absent","/docker/../docker/container","/docker/container/","/"})
    {
        uint64_t headroom=99;
        assert(!NativeCgroupV1Walk(fdinfo.Get(),mountID,root.Get(),bad,headroom) && !headroom);
    }
    const string limit=leaf+"/memory.limit_in_bytes";
    assert(unlink(limit.c_str())==0);
    check(false,0);
    assert(symlink((parent+"/memory.limit_in_bytes").c_str(),limit.c_str())==0);
    check(false,0);
    assert(unlink(limit.c_str())==0);
    Write(leaf,"memory.limit_in_bytes","536870912\n");
    uint64_t headroom=99;
    assert(!NativeCgroupV1Walk(fdinfo.Get(),mountID+1,root.Get(),"/docker/container",headroom) && !headroom);
    check(true,526385152);
}

int main( int argc, char **argv )
{
    assert(argc==2);
    TestMembership();
    TestMount();
    TestWalk(argv[1]);
    cout << "PASS: native cgroup v1 parser, mount, and hierarchy walk" << endl;
}
