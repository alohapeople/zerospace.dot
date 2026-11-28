#import "ZSServiceRuntime.h"
#include <sys/stat.h>
#include <fcntl.h>
#include <unistd.h>
#include <errno.h>

void ZSSetError(NSError **error, NSString *code) {
    if (error) *error = [NSError errorWithDomain:@"ZeroSpace" code:1
                                      userInfo:@{NSLocalizedDescriptionKey:code}];
}
NSString *ZSRootPath(void) { return [NSHomeDirectory() stringByAppendingPathComponent:@"Library/Application Support/ZeroSpace"]; }
BOOL ZSNoLinks(NSString *path) {
    if (!path.isAbsolutePath) return NO;
    NSArray<NSString *> *parts = [path componentsSeparatedByString:@"/"];
    for (NSUInteger i=1;path.length>1 && i<parts.count;i++) {
        if (!parts[i].length || [parts[i] isEqual:@"."] || [parts[i] isEqual:@".."]) return NO;
    }
    for (NSString *p = path; p.length > 1; p = p.stringByDeletingLastPathComponent) {
        struct stat s;
        if (lstat(p.fileSystemRepresentation, &s) == 0) { if (S_ISLNK(s.st_mode)) return NO; }
        else if (errno != ENOENT) return NO;
    }
    return YES;
}
BOOL ZSPrivateDirectory(NSString *path, BOOL create, NSError **error) {
    if (!ZSNoLinks(path)) { ZSSetError(error,@"NATIVE_PATH_UNSAFE"); return NO; }
    struct stat s;
    if (lstat(path.fileSystemRepresentation,&s) != 0 && errno == ENOENT && create) {
        NSString *parent = path.stringByDeletingLastPathComponent;
        if (lstat(parent.fileSystemRepresentation,&s) != 0 && !ZSPrivateDirectory(parent,YES,error)) return NO;
        if (mkdir(path.fileSystemRepresentation,0700) && errno != EEXIST) { ZSSetError(error,@"NATIVE_DIRECTORY_FAILED"); return NO; }
    }
    if (lstat(path.fileSystemRepresentation,&s) || !S_ISDIR(s.st_mode) || s.st_uid != getuid() || (s.st_mode & 0777) != 0700) {
        ZSSetError(error,@"NATIVE_DIRECTORY_UNSAFE"); return NO;
    }
    return YES;
}
BOOL ZSWriteAll(int fd, const void *bytes, size_t length) {
    const unsigned char *p = bytes;
    while (length) {
        ssize_t n = write(fd,p,length);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) return NO;
        p += n; length -= (size_t)n;
    }
    return YES;
}
NSData *ZSReadData(NSString *path, NSUInteger limit, BOOL privateRecord, NSError **error) {
    if (!ZSNoLinks(path)) { ZSSetError(error,@"NATIVE_PATH_UNSAFE"); return nil; }
    int fd = open(path.fileSystemRepresentation,O_RDONLY|O_NOFOLLOW|O_NONBLOCK|O_CLOEXEC);
    struct stat before, after, entry;
    if (fd < 0) { ZSSetError(error,@"NATIVE_RECORD_UNAVAILABLE"); return nil; }
    BOOL valid = !fstat(fd,&before) && S_ISREG(before.st_mode)
                 && (!privateRecord || (before.st_uid == getuid() && (before.st_mode & 0777) == 0600))
                 && before.st_size >= 0 && (uint64_t)before.st_size <= limit;
    NSMutableData *data = [NSMutableData data]; unsigned char buffer[4096];
    while (valid) {
        ssize_t count = read(fd,buffer,sizeof buffer);
        if (count < 0 && errno == EINTR) continue;
        if (count < 0) { valid = NO; break; }
        if (!count) break;
        if (data.length + count > limit) { valid = NO; break; }
        [data appendBytes:buffer length:(NSUInteger)count];
    }
    valid = valid && !fstat(fd,&after) && !lstat(path.fileSystemRepresentation,&entry)
            && S_ISREG(entry.st_mode) && before.st_dev == entry.st_dev && before.st_ino == entry.st_ino
            && data.length == (NSUInteger)before.st_size && before.st_size == after.st_size && after.st_size == entry.st_size
            && before.st_mtimespec.tv_sec == after.st_mtimespec.tv_sec
            && before.st_mtimespec.tv_nsec == after.st_mtimespec.tv_nsec
            && after.st_mtimespec.tv_sec == entry.st_mtimespec.tv_sec
            && after.st_mtimespec.tv_nsec == entry.st_mtimespec.tv_nsec;
    close(fd);
    if (!valid) { ZSSetError(error,@"NATIVE_RECORD_INVALID"); return nil; }
    return data;
}
NSDictionary *ZSReadObject(NSString *path, NSUInteger limit, NSError **error) {
    NSData *data=ZSReadData(path,limit,YES,error); if(!data)return nil;
    id object = [NSJSONSerialization JSONObjectWithData:data options:0 error:error];
    if (![object isKindOfClass:NSDictionary.class]) { ZSSetError(error,@"NATIVE_RECORD_INVALID"); return nil; }
    return object;
}
static BOOL WriteObject(NSString *path, NSDictionary *object, BOOL privateParent, NSError **error) {
    if (!ZSNoLinks(path)) { ZSSetError(error,@"NATIVE_PATH_UNSAFE");return NO; }
    NSString *parent=path.stringByDeletingLastPathComponent;
    if(privateParent) {if(!ZSPrivateDirectory(parent,YES,error))return NO;}
    else {
        struct stat info;
        if(lstat(parent.fileSystemRepresentation,&info) || !S_ISDIR(info.st_mode) || info.st_uid!=getuid() || (info.st_mode&0022)) {
            ZSSetError(error,@"NATIVE_DIRECTORY_UNSAFE");return NO;
        }
    }
    NSData *data = [NSJSONSerialization dataWithJSONObject:object options:NSJSONWritingSortedKeys error:error];
    if (!data) return NO;
    NSString *temporary = [path.stringByDeletingLastPathComponent stringByAppendingPathComponent:
                           [NSString stringWithFormat:@".%@.%@.tmp",path.lastPathComponent,NSUUID.UUID.UUIDString]];
    int fd = open(temporary.fileSystemRepresentation,O_WRONLY|O_CREAT|O_EXCL|O_NOFOLLOW|O_CLOEXEC,0600);
    if (fd < 0) { ZSSetError(error,@"NATIVE_RECORD_WRITE_FAILED"); return NO; }
    BOOL ok = ZSWriteAll(fd,data.bytes,data.length) && ZSWriteAll(fd,"\n",1) && !fsync(fd);
    if (close(fd)) ok = NO;
    if (ok) ok = !rename(temporary.fileSystemRepresentation,path.fileSystemRepresentation);
    int directory = open(path.stringByDeletingLastPathComponent.fileSystemRepresentation,O_RDONLY|O_CLOEXEC);
    if (ok) ok = directory >= 0 && !fsync(directory);
    if (directory >= 0) close(directory);
    if (!ok) { unlink(temporary.fileSystemRepresentation); ZSSetError(error,@"NATIVE_RECORD_WRITE_FAILED"); }
    return ok;
}
BOOL ZSWriteObject(NSString *path, NSDictionary *object, NSError **error) {return WriteObject(path,object,YES,error);}
BOOL ZSWriteObjectInOwnedDirectory(NSString *path, NSDictionary *object, NSError **error) {return WriteObject(path,object,NO,error);}
