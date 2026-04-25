### mv

When you use the command mv to rename a directory, you have to be in the directory where this file/directory finds. 

### What is the best way to search in a shell?

I have two option `grep` and `find`, search with these options and structure better the understanding at the moment you need to search a file, what is useful for each field?

### grep

With grep we search inside the files, the text, (for now specially for file texts). 

```bash
grep import script.py
#Search the word 'import' inside the script.py

#To search with text longers as 'hubo amor', you have to use these brackets.
grep 'hubo amor' -r # with the flag -r search in the subdirectories.
```
