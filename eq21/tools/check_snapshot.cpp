// Read-only balance preview of Bitcoin Core's pinned 965000 AssumeUTXO v2 file.
// Reconstruct HASH_SERIALIZED in Core's per-txid, numeric-vout order.
// No wallet keys, consensus changes, chainstate writes or block replay.
#include <algorithm>
#include <array>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <iostream>
#include <memory>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

#include <openssl/ec.h>
#include <openssl/evp.h>
#include <openssl/obj_mac.h>
#include <openssl/sha.h>
#include <sys/stat.h>

using Byte = std::uint8_t;
using Bytes = std::vector<Byte>;
using Hash = std::array<Byte,32>;
using U64 = std::uint64_t;
constexpr U64 FILE_BYTES = 9468312119ULL, COUNT = 165734792ULL, CAP = 2100000000000000ULL;
constexpr auto BASE = "00000000000000000001595977e6000ce56129f5c9b4073e31ccc30b90b97da9";
constexpr auto EXPECTED = "4a8d794337118c0c615b574f817c7306c687584a537184b8d233df42bf477ec2";

static void check(bool ok, const char* msg) {
    if (!ok) throw std::runtime_error(msg);
}

static std::string display(const Hash& hash) {
    constexpr char digits[] = "0123456789abcdef";
    std::string hex;
    for (auto i=hash.rbegin(); i!=hash.rend(); ++i) {
        hex.push_back(digits[*i>>4]);
        hex.push_back(digits[*i&15]);
    }
    return hex;
}

class Reader {
    struct Close { void operator()(FILE* f) const { std::fclose(f); } };
    std::unique_ptr<FILE, Close> file;
    Bytes buf = Bytes(1024*1024);
    size_t pos=0, end=0;
    const bool follow, stream;
    std::chrono::steady_clock::time_point until = std::chrono::steady_clock::now()+std::chrono::hours(1);
public:
    U64 offset=0;
    Reader(const char* name, bool tail): file(std::strcmp(name,"-")==0?stdin:std::fopen(name,"rb")),
                                        follow(tail),stream(file.get()==stdin) {
        check(bool(file),"cannot open input");
        if (stream) { check(!follow,"cannot follow stdin"); return; }
        struct stat st{};
        check(fstat(fileno(file.get()), &st)==0 && S_ISREG(st.st_mode),"expected a regular file");
    }
    Byte next() {
        while (pos==end) {
            check(offset<FILE_BYTES,"unexpected end of snapshot");
            end=std::fread(buf.data(),1,buf.size(),file.get());
            pos=0;
            if (!end) {
                check(!std::ferror(file.get()) && follow && std::chrono::steady_clock::now()<until,
                      "short read or stalled transfer");
                std::clearerr(file.get());
                std::this_thread::sleep_for(std::chrono::milliseconds(500));
            }
        }
        ++offset;
        return buf[pos++];
    }
    U64 le(unsigned n) {
        U64 v=0;
        for (unsigned i=0;i<n;i++) v|=U64(next())<<(8*i);
        return v;
    }
    Hash hash() {
        Hash v{};
        for (Byte& b:v) b=next();
        return v;
    }
    U64 compact() {
        unsigned b=next();
        if (b<253) return b;
        U64 x=le(1U<<(b-252));
        check(x>=(b==253?253ULL:b==254?65536ULL:4294967296ULL),"noncanonical count");
        return x;
    }
    U64 var() {
        U64 v=0;
        for (int i=0;i<10;i++) {
            Byte b=next();
            check(v<=(UINT64_MAX>>7),"overflowing varint");
            v=(v<<7)|(b&127);
            if (b<128) return v;
            check(v!=UINT64_MAX,"overflowing varint");
            ++v;
        }
        throw std::runtime_error("long varint");
    }
    void finish() {
        if (stream) {
            check(offset==FILE_BYTES && pos==end && std::fgetc(file.get())==EOF &&
                  !std::ferror(file.get()),"wrong stream size or trailing data");
            return;
        }
        struct stat st{};
        check(fstat(fileno(file.get()),&st)==0 && st.st_size==static_cast<off_t>(FILE_BYTES)
              && offset==FILE_BYTES && pos==end,"wrong file size or trailing data");
    }
};

static U64 sats(U64 x) {
    if (!x) return 0;
    --x;
    unsigned e=x%10;
    x/=10;
    check(x<=CAP,"amount out of range");
    U64 n=e<9?(x/9)*10+(x%9)+1:x+1;
    for (unsigned i=0;i<e;++i) {
        check(n<=CAP/10,"amount overflow");
        n*=10;
    }
    check(n<=CAP,"invalid value");
    return n;
}

static void put(Bytes& buf,U64 x,unsigned n) {
    for (unsigned i=0;i<n;++i) buf.push_back(static_cast<Byte>(x>>(8*i)));
}

static void script(Reader& r,Bytes& out) {
    U64 type=r.var();
    if (type>=6) {
        U64 n=type-6;
        check(n<=10000,"oversize script");
        if (n<253) put(out,n,1);
        else {out.push_back(253);put(out,n,2);}
        for (U64 i=0;i<n;++i) out.push_back(r.next());
    } else if (type<=1) {
        if (!type) out.insert(out.end(),{25,0x76,0xa9,20});
        else out.insert(out.end(),{23,0xa9,20});
        for (unsigned i=0;i<20;++i) out.push_back(r.next());
        if (!type) out.push_back(0x88);
        out.push_back(type?0x87:0xac);
    } else {
        Byte key[33]{};
        key[0]=static_cast<Byte>(2+(type&1));
        for (int i=1;i<=32;++i) key[i]=r.next();
        if (type<4) {
            out.insert(out.end(),{35,33});
            out.insert(out.end(),key,key+33);
        } else {
            static std::unique_ptr<EC_GROUP,decltype(&EC_GROUP_free)> group(
                EC_GROUP_new_by_curve_name(NID_secp256k1),EC_GROUP_free);
            check(bool(group),"missing public key decoder");
            std::unique_ptr<EC_POINT,decltype(&EC_POINT_free)> point(EC_POINT_new(group.get()),EC_POINT_free);
            Byte full[65];
            check(point && EC_POINT_oct2point(group.get(),point.get(),key,33,nullptr)==1 &&
                  EC_POINT_point2oct(group.get(),point.get(),POINT_CONVERSION_UNCOMPRESSED,
                                     full,65,nullptr)==65,"invalid stored public key");
            out.insert(out.end(),{67,65});
            out.insert(out.end(),full,full+65);
        }
        out.push_back(0xac);
    }
}

struct Output {U64 index; size_t start, end;};

static void run(Reader& r) {
    const Byte header[]={0x75,0x74,0x78,0x6f,0xff,2,0,0xf9,0xbe,0xb4,0xd9};
    for (Byte b:header) check(r.next()==b,"wrong network or file format");
    check(display(r.hash())==BASE && r.le(8)==COUNT,"wrong base or output count");
    std::unique_ptr<EVP_MD_CTX,decltype(&EVP_MD_CTX_free)> ctx(EVP_MD_CTX_new(),EVP_MD_CTX_free);
    check(ctx && EVP_DigestInit_ex(ctx.get(),EVP_sha256(),nullptr)==1,"digest unavailable");
    U64 seen=0,total=0,immature=0,groups=0,report=10000000;
    Bytes values;
    std::vector<Output> outputs;
    Hash prev{};
    while (seen<COUNT) {
        auto id=r.hash();
        check(!groups || prev<id,"out of order transaction");
        prev=id;
        ++groups;
        U64 n=r.compact();
        check(n && n<=COUNT-seen && n<=111111,"invalid output group");
        values.clear();
        outputs.clear();
        for (U64 i=0;i<n;++i) {
            U64 index=r.compact(),code=r.var(),value=sats(r.var());
            check(index<111111 && (code>>1)<=965000 && total<=CAP-value,"invalid output");
            total+=value;
            if ((code&1) && (code>>1)+100>965001) immature+=value;
            size_t start=values.size();
            put(values,index,4);put(values,code,4);put(values,value,8);
            script(r,values);
            check(values.size()<=8000000,"oversize group");
            outputs.push_back({index,start,values.size()});
        }
        if (n>1) std::sort(outputs.begin(),outputs.end(),[](auto a,auto b){return a.index<b.index;});
        for (size_t i=0;i<outputs.size();++i) {
            auto o=outputs[i];
            check(i==0 || outputs[i-1].index<o.index,"duplicate outpoint");
            check(EVP_DigestUpdate(ctx.get(),id.data(),32)==1 &&
                  EVP_DigestUpdate(ctx.get(),values.data()+o.start,o.end-o.start)==1,"digest failed");
        }
        seen+=n;
        if (seen>=report) {
            std::cerr<<"Pending verification: "<<seen<<" outputs, "<<r.offset<<" bytes\n";
            report+=10000000;
        }
    }
    r.finish();
    Hash first{},final{};
    unsigned len=0;
    check(EVP_DigestFinal_ex(ctx.get(),first.data(),&len)==1 && len==32 &&
          SHA256(first.data(),32,final.data())!=nullptr,"digest finalization failed");
    check(display(final)==EXPECTED,"Core HASH_SERIALIZED mismatch");
    std::cout<<"Verified mainnet 965000, HASH_SERIALIZED="<<display(final)
             <<" outputs="<<seen<<" transactions_with_unspent_outputs="<<groups
             <<" total_sats="<<total<<" immature_for_965001_sats="<<immature<<std::endl;
}

int main(int argc,char** argv) {
    try {
        check(argc==2 || (argc==3 && std::string(argv[2])=="--follow"),"usage: check_snapshot FILE [--follow]");
        Reader r(argv[1],argc==3);
        run(r);
        return 0;
    } catch (const std::exception& e) {
        std::cerr<<e.what()<<'\n';
        return 1;
    }
}
