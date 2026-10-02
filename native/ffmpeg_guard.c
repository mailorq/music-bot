#define _GNU_SOURCE
#include <signal.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/types.h>
#include <unistd.h>

int main(int argc, char *argv[]) {
    if (argc < 1 || argv[0] == NULL) {
        return 64;
    }
    const char *name = strrchr(argv[0], '/');
    name = name == NULL ? argv[0] : name + 1;
    const char *target;
    if (strcmp(name, "ffmpeg") == 0) {
        target = "/usr/bin/ffmpeg";
    } else if (strcmp(name, "ffprobe") == 0) {
        target = "/usr/bin/ffprobe";
    } else if (strcmp(name, "python-guard") == 0) {
        target = "/app/.venv/bin/python";
    } else {
        return 64;
    }
    pid_t parent = getppid();
    if (prctl(PR_SET_PDEATHSIG, SIGKILL) != 0 || getppid() != parent) {
        return 70;
    }
    // python locates its virtualenv relative to argv[0]
    argv[0] = (char *)target;
    execv(target, argv);
    return 71;
}
