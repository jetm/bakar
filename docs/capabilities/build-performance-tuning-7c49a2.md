# `build-performance-tuning`: a requirement is added that a failed link log write prints nothing

**Delivered by:** split-large-modules
**Modules touched:** other, tests

## Delivery Note

Invocation: bakar clean-cache / bakar stop / bakar build / bakar graph / bakar setup
Precondition: improve-iteration-5 is merged
Success signal: the seven fixed cases behave as above and every other command behaves as before
Silent failure: a test keeps patching the old module path, so it passes while no longer intercepting the moved function
