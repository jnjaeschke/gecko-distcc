cxx = $(LLVM_BIN)/clang++
llvm_config = $(LLVM_BIN)/llvm-config
cxxflags := $(shell $(llvm_config) --cxxflags)
ldflags := $(shell $(llvm_config) --ldflags)
objects := $(patsubst %.cpp,%.o,$(shell cat sources.txt))
defines := $(shell cat defines.txt)

libclang-plugin.dylib: $(objects)
	$(cxx) -shared -fuse-ld=lld -stdlib=libc++ $(ldflags) -Wl,-flat_namespace -Wl,-undefined,suppress -o $@ $(objects) -lclangASTMatchers

%.o: %.cpp
	$(cxx) $(cxxflags) -stdlib=libc++ -fPIC -fno-rtti -fno-exceptions -O2 $(defines) -I. -Ibuild/clang-plugin -c $< -o $@
